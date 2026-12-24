"""The registration facts of a C or C++ file (`registrations.py` lists the keys): struct
members that hold a function, the initialisers that put functions in them or in an array,
table macros, and the calls made through a member or an element.

One tree-sitter query finds the nodes. A file with a call through a named receiver is
walked again by `CppReceiverTyper`, for the receiver's type. A C file parses with the C++
grammar.

What is left out, because it states no function: a constant (an ALL-CAPS name, an
enumerator or a variable of the file), an element after a designator, a macro or a
preprocessor line, whose position is not known, and in a table that a function builds on
each call any name that is not a function of the file, since it may be a local variable.
The entries of a table whose struct type has no name state nothing: they have no key. Nor
have those of a struct inside a struct, but a list inside a struct's is one of an array of
functions unless the file says that the member is something else. In a C++ file `x.f(...)`
is a call of a method unless the file declares `f` as a function member or the call is
written `(*x.f)(...)` or `x.f[i](...)`."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from functools import cached_property, lru_cache
from typing import Any, NamedTuple

from server.code.domain.extract.cpp_receivers import CppReceiverTyper, type_name_of
from server.code.domain.extract.registrations import Registration
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.treesitter import ParsedFile, _cpp_language, node_text
from server.code.domain.index.overlay_merge import without_template_arguments

_NODES = """
(type_definition) @typedef
(alias_declaration) @alias
(enumerator name: (_) @enumerator)
(struct_specifier body: (_)) @struct
(class_specifier body: (_)) @struct
(struct_specifier name: (_) @tag)
(class_specifier name: (_) @tag)
(union_specifier name: (_) @tag)
(enum_specifier name: (_) @tag)
(namespace_definition !name) @unnamed
(declaration) @declaration
(parameter_declaration) @parameter
(optional_parameter_declaration) @parameter
(expression_statement (call_expression function: (identifier) @macro))
(call_expression function: [
  (field_expression) (subscript_expression) (parenthesized_expression)]) @call
"""
_CAPS = re.compile(r"[A-Z][A-Z0-9_]*")
# a type name that says its values are functions, when another file defines the type
_FUNCTION_TYPE = re.compile(r"(?:Proc|Func|Fn|Callback|Handler|_fn|_cb|_func|_handler)(?:_t)?$")
_NAMES = frozenset({"identifier", "field_identifier", "type_identifier", "qualified_identifier"})
_RECORDS = frozenset({"struct_specifier", "class_specifier", "union_specifier"})
# what a call puts around the member or the array it goes through
_AROUND = frozenset({"parenthesized_expression", "pointer_expression", "subscript_expression"})
_CONDITIONALS = frozenset({
    "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif", "preproc_elifdef",
})  # fmt: skip
# in a struct, what can hold any number of members: a macro with arguments, an `#include`
_OPAQUE = frozenset({"declaration", "preproc_call"})
_HEADERS = (".h", ".hpp", ".hxx", ".ipp", ".inl")  # of the C++ suffixes, what others include


@lru_cache(maxsize=1)
def _query() -> Any:
    import tree_sitter

    return tree_sitter.Query(_cpp_language(), _NODES)


class _Declared(NamedTuple):
    name: str
    dims: int  # array dimensions
    function: bool  # a function, or a pointer to one
    pointer: bool  # a pointer, to a function when `function`
    const: bool


def _declared(node: Any, source: bytes, const: bool = False) -> _Declared:
    """What a declarator declares: `handlers` of `(*handlers[])(int)`, one dimension, a
    pointer to a function. One without a name, as in `using T = void (*)(int)`, is abstract.
    `const`: whether the type before it is, which a pointer to that type is not."""
    dims, function, pointer = 0, False, False
    while node is not None and node.type not in _NAMES:
        kind = node.type.removeprefix("abstract_")
        inner = node.child_by_field_name("declarator")
        if kind == "array_declarator":
            dims += 1
        elif kind == "function_declarator":
            function = True  # a `*` before it is of what the function returns
            # `(*f)(int)` and `(&f)(int)` lead to a function, `(f)(int)` is one
            pointer = (
                inner is not None
                and inner.type.endswith("parenthesized_declarator")
                and not {"*", "&"}.isdisjoint(node_text(inner, source))
            )
        elif kind == "pointer_declarator":
            pointer, const = True, "const" in _said(node, source)
        elif inner is None and node.named_children:
            inner = node.named_children[-1]
        node = inner
    name = node_text(node, source) if node is not None else ""
    return _Declared(name, dims, function, pointer, const)


def _said(node: Any, source: bytes) -> set[str]:
    """The words a declaration or a `*` is written with: `static`, `extern`, `const`."""
    words = ("storage_class_specifier", "type_qualifier")
    return {node_text(c, source) for c in node.children if c.type in words}


class _Table(NamedTuple):
    name: str
    receiver: str  # the file's path when no other file can name the variable
    struct: str  # the type of the variable or of its elements, '' when it is no struct
    functions: bool  # whether an element of the array can be a function
    local: bool  # whether an initialiser can name a local variable: a table of a function
    key: str  # of a function that is an element of the array


_NO_TABLE = _Table("", "", "", functions=False, local=False, key="")


def _may_hold(written: Any, declared: _Declared) -> bool:
    """Whether an element of an array can be a function: one of a primitive or a `struct`
    type is none."""
    return declared.function or (written is not None and written.type in _NAMES)


def _members(body: Any, known: bool) -> Iterator[tuple[Any, bool]]:
    """A struct's members in order, each with whether its position is known. A build may
    leave out one inside `#if`, and a macro or a line with a syntax error can stand for any
    number of them: each moves every member after it."""
    for child in body.named_children:
        if child.type in _CONDITIONALS:
            known = False
            yield from _members(child, known)
        else:
            known = known and not (child.has_error or child.type in _OPAQUE or _is_macro(child))
            yield child, known


def _is_macro(member: Any) -> bool:
    """Whether a struct's member is a name alone, as in `OPS_HEADER;`."""
    return (
        member.type == "field_declaration"
        and member.child_by_field_name("declarator") is None
        and member.child_by_field_name("type").type == "type_identifier"
    )


def _items(values: Any) -> list[Any]:
    """The elements of a list; the grammar reads a preprocessor line in one as an ERROR."""
    return [c for c in values.named_children if c.type not in ("comment", "ERROR")]


def _bare(name: str) -> str:
    return name.rsplit("::", 1)[-1]


def _line(node: Any) -> int:
    return int(node.start_point[0]) + 1


def table_facts(pf: ParsedFile, path: str) -> list[Registration]:
    file = _File(pf, path)
    # in this order: the calls read what the members and the tables declare
    return [*file.fields(), *file.tables(), *file.macros(), *file.calls()]


class _File:
    def __init__(self, pf: ParsedFile, path: str) -> None:
        import tree_sitter

        self._pf, self._source = pf, pf.source
        self._path = path
        self._in_c = path.endswith(".c")  # `.C` is C++
        self._in_header = path.lower().endswith(_HEADERS)
        found = tree_sitter.QueryCursor(_query()).captures(pf.tree.root_node)
        # in source order, which the binding does not promise: a cut keeps the file's start
        self._nodes: dict[str, list[Any]] = defaultdict(
            list, {name: sorted(nodes, key=lambda n: n.byte_range) for name, nodes in found.items()}
        )
        functions = [s for s in pf.symbols if s.kind in ("function", "test") and s.has_body]
        self._enclosing = last_span_at([(s.start_line, s.end_line, s) for s in functions])
        self._own: dict[str, set[str]] = defaultdict(set)  # bare name -> qualified names
        for s in functions:
            self._own[s.name].add(s.qualified_name)
        self._tags = {_bare(node_text(n, self._source)) for n in self._nodes["tag"]}
        self._aliases: dict[str, str] = {}
        self._function_types: set[str] = set()
        self._pointers: set[str] = set()  # typedefs of a pointer
        self._typedef_of: dict[int, str] = {}  # an unnamed struct node's id -> its typedef
        self._other_names: dict[str, list[str]] = defaultdict(list)  # type -> its typedefs
        self._read_types()
        self._data = {node_text(n, self._source) for n in self._nodes["enumerator"]}
        self._private: set[tuple[int, str]] = set()  # (scope, variable no other file can name)
        self._extern: set[str] = set()  # the variables declared `extern` so far
        self._tables: list[tuple[Any, int, _Table]] = []  # (initialiser, dimensions, table)
        self._read_variables()
        self._function_fields: set[str] = set()
        # a member's key -> its dimensions when it is an array that can hold functions, else 0
        self._member_dims: dict[str, int] = {}

    def _read_types(self) -> None:
        for node in self._nodes["typedef"]:
            declarators = node.children_by_field_name("declarator")
            named = [_declared(d, self._source) for d in declarators]
            # `uint8_t` has no name: the grammar knows it as a primitive type
            self._read_type(node.child_by_field_name("type"), [d for d in named if d.name])
        for node in self._nodes["alias"]:
            name = node_text(node.child_by_field_name("name"), self._source)
            written = node.child_by_field_name("type")
            declared = _declared(written.child_by_field_name("declarator"), self._source)
            self._read_type(written.child_by_field_name("type"), [declared._replace(name=name)])
        for name in self._aliases:
            target = self._folded(name)
            if target != name and name not in self._pointers:
                self._other_names[target].append(name)

    def _read_type(self, written: Any, named: list[_Declared]) -> None:
        """The names one `typedef` or `using` gives the type `written`."""
        self._pointers.update(t.name for t in named if t.pointer)
        self._function_types.update(t.name for t in named if t.function)
        types = [t for t in named if not t.function]
        self._aliases.update((t.name, type_name_of(written, self._source)) for t in types)
        if types and written.type in _RECORDS and not written.child_by_field_name("name"):
            # the struct's name is its first typedef, of no pointer when it has one
            first = min(types, key=lambda t: t.pointer).name
            self._typedef_of[written.id] = first
            self._aliases.update((t.name, first) for t in types if t.name != first)

    def _read_variables(self) -> None:
        """Which declared names are variables, so no function, which of them no other file
        can name, and the tables: the variables with a brace list."""
        for parameter in self._nodes["parameter"]:
            if scope := self._scope(parameter):  # 0: a prototype's
                declarator = parameter.child_by_field_name("declarator")
                self._private.add((scope, _declared(declarator, self._source).name))
        for declaration in self._nodes["declaration"]:
            written = declaration.child_by_field_name("type")
            type_name = type_name_of(written, self._source)
            said = _said(declaration, self._source)
            if declaration.parent.type == "linkage_specification":
                said.add("extern")  # `extern "C" T x;`: with braces the parent is their list
            scope, static = self._scope(declaration), "static" in said
            for declarator in declaration.children_by_field_name("declarator"):
                values = None
                if declarator.type == "init_declarator":
                    values = declarator.child_by_field_name("value")
                    declarator = declarator.child_by_field_name("declarator")
                var = _declared(declarator, self._source, "const" in said)
                if var.function and not var.pointer:
                    continue  # a function's declaration
                if "extern" in said:
                    self._extern.add(var.name)
                private = self._is_private(var, declaration, said, scope)
                if private:
                    self._private.add((scope, var.name))
                # an initialiser can name a variable that outlives the call
                if (static or not scope) and (
                    var.dims
                    or var.pointer
                    or values is not None
                    or not self._declares_function(type_name)
                ):
                    self._data.add(var.name)
                if values is not None and values.type == "initializer_list":
                    struct = self._folded(type_name)
                    table = _Table(
                        var.name,
                        self._path if private else "",
                        "" if struct.startswith("std::") else struct,
                        functions=_may_hold(written, var),
                        local=scope > 0 and not static,
                        key=f"{var.name}[]",
                    )
                    self._tables.append((values, var.dims, table))

    def _is_private(self, var: _Declared, node: Any, said: set[str], scope: int) -> bool:
        """Whether no other file can name a variable. Every file that includes a header has
        the header's, a `static` one too. C++ also keeps to its file what an unnamed
        namespace holds and what is `const`, unless a declaration up to it says `extern`."""
        if scope:
            return "extern" not in said
        if self._in_header:
            return False
        constant = (
            (var.const or "constexpr" in said)
            and "inline" not in said
            and var.name not in self._extern
            and "::" not in var.name  # a class's static member
        )
        unnamed = (n.byte_range for n in self._nodes["unnamed"])
        return "static" in said or (
            not self._in_c
            and (constant or any(start < node.start_byte < end for start, end in unnamed))
        )

    def _scope(self, node: Any) -> int:
        """The first line of the function that holds `node`, 0 outside one."""
        function = self._enclosing(_line(node))
        return function.start_line if function is not None else 0

    def _chain(self, name: str) -> list[str]:
        """`name` and the types it stands for by the typedefs of the file."""
        chain = [name]
        while (target := self._aliases.get(chain[-1])) and target not in chain:
            chain.append(target)
        return chain

    def _folded(self, name: str) -> str:
        return self._chain(name)[-1]

    def _is_function_type(self, name: str) -> bool:
        """Whether a value of the type is a function or a pointer to one. What a type is
        named says so only when the file does not say what the type is."""
        folded = self._folded(name)
        return folded in self._function_types or (
            folded not in self._aliases
            and _bare(folded) not in self._tags
            and bool(_FUNCTION_TYPE.search(folded))
        )

    def _declares_function(self, name: str) -> bool:
        """Whether `T name;` declares a function: `T` is a typedef of one, not of a pointer
        to one. A type that another file defines is taken for one of a function when its name
        says function."""
        return self._is_function_type(name) and self._pointers.isdisjoint(self._chain(name))

    # -- the struct's members ----------------------------------------------------------

    def fields(self) -> Iterator[Registration]:
        for node in self._nodes["struct"]:
            named = node.child_by_field_name("name")
            name = (
                _bare(node_text(named, self._source))
                if named is not None
                else self._typedef_of.get(node.id)
            )
            if name:  # another file writes the type by any of its names
                names = [name, *self._other_names[name]]
                yield from self._fields_of(node, names)

    def _fields_of(self, node: Any, names: list[str]) -> Iterator[Registration]:
        position = 0
        # an initialiser gives the base classes first
        plain = all(c.type != "base_class_clause" for c in node.named_children)
        for member, known in _members(node.child_by_field_name("body"), known=plain):
            if member.type != "field_declaration" or "static" in _said(member, self._source):
                continue
            written = member.child_by_field_name("type")
            declarators = member.children_by_field_name("declarator")
            if not declarators and written is not None and written.type in _RECORDS:
                if written.child_by_field_name("name") is None:  # an anonymous union
                    self._member_dims[f"{names[0]}#{position}"] = 0
                    position += 1
            for declarator in declarators:
                field = _declared(declarator, self._source)
                name = field.name
                if not name or (field.function and not field.pointer):
                    continue  # an unnamed bit-field, or a method
                dims = field.dims if _may_hold(written, field) else 0
                self._member_dims[f"{names[0]}.{name}"] = dims
                if known:
                    self._member_dims[f"{names[0]}#{position}"] = dims
                if field.function or self._is_function_type(type_name_of(written, self._source)):
                    self._function_fields.add(name)
                    at = _line(declarator)
                    if known:
                        for struct in names:
                            yield Registration("field", f"{struct}#{position}", at, name, struct)
                    yield Registration("field", f"*.{name}", at, name, names[0])
                position += 1

    # -- the tables --------------------------------------------------------------------

    def tables(self) -> Iterator[Registration]:
        for values, dims, table in self._tables:
            yield from self._list(values, table, dims)

    def _list(self, values: Any, table: _Table, dims: int) -> Iterator[Registration]:
        return self._array(values, table, dims) if dims else self._entry(values, table)

    def _array(self, values: Any, table: _Table, dims: int) -> Iterator[Registration]:
        for item in _items(values):
            value = item
            if item.type == "initializer_pair":
                designators = item.children_by_field_name("designator")
                if any(d.type == "field_designator" for d in designators):
                    continue  # `[0].f = g`: `g` is no element but in a member of one
                value = item.child_by_field_name("value")
            if value is not None and value.type == "compound_literal_expression":
                value = value.child_by_field_name("value")  # also what follows `#ifdef NAME`
            if value is None:
                continue
            if value.type == "initializer_list":
                yield from self._list(value, table, dims - 1)
            elif macro := self._macro_of(value):
                yield from self._arguments(value, macro, table)
            elif table.functions and (symbol := self._function(value, table.local)):
                at = _line(value)
                yield Registration("table", table.key, at, symbol, table.name, table.receiver)

    def _entry(self, values: Any, table: _Table) -> Iterator[Registration]:
        """The functions one struct's initialiser puts in its members."""
        known = True  # whether the next element's position is
        elements = (c for c in values.named_children if c.type != "comment")
        for position, item in enumerate(elements):
            if item.type == "ERROR":
                known = False  # an `#ifdef`: a build may leave out what follows it
                continue
            if item.type == "initializer_pair":
                known = False
                designators = item.children_by_field_name("designator")
                if len(designators) != 1 or designators[0].type != "field_designator":
                    continue  # `.a.b`: a member of a type not written here
                value = item.child_by_field_name("value")
                key = f"{table.struct}{node_text(designators[0], self._source)}"
            elif macro := self._macro_of(item):
                known = False
                yield from self._arguments(item, macro, table)
                continue
            elif known:
                value, key = item, f"{table.struct}#{position}"
            else:
                continue
            if not table.struct:
                continue
            if value is not None and value.type == "initializer_list":
                # an array of functions, unless the file says that the member is none
                member = table._replace(receiver="", struct="", functions=True, key=key)
                yield from self._list(value, member, self._member_dims.get(key, 1))
            elif symbol := self._function(value, table.local):
                yield Registration("table", key, _line(value), symbol, table.name)

    # -- the macros --------------------------------------------------------------------

    def macros(self) -> Iterator[Registration]:
        for name in self._nodes["macro"]:
            if not self._scope(name) and (macro := self._macro_of(name.parent)):
                yield from self._arguments(name.parent, macro, _NO_TABLE)

    def _macro_of(self, node: Any) -> str:
        """The ALL-CAPS name `node` calls, '' for any other node."""
        if node.type != "call_expression":
            return ""
        called = node.child_by_field_name("function")
        name = node_text(called, self._source) if called.type == "identifier" else ""
        return name if _CAPS.fullmatch(name) else ""

    def _arguments(self, call: Any, macro: str, table: _Table) -> Iterator[Registration]:
        for argument in _items(call.child_by_field_name("arguments")):
            if symbol := self._function(argument, table.local):
                yield Registration("table", f"{macro}()", _line(argument), symbol, table.name)

    # -- a function's name -------------------------------------------------------------

    def _function(self, value: Any, local: bool) -> str:
        """The function a value names, through a cast, parentheses and `&`: its qualified
        name under the file's path when the file defines it, since another file can define
        one of the same name, else its bare name; '' when it names none. `local`: the value
        may be a local variable, so only a function of the file counts."""
        node = _uncast(value)
        if node is None or node.type not in ("identifier", "qualified_identifier"):
            return ""
        name = node_text(node, self._source)
        bare = _bare(name)
        if _CAPS.fullmatch(bare):
            return ""
        own = self._own.get(bare)
        if own is None:
            return "" if local or bare in self._data else bare
        named = {q for q in own if q == name or q.endswith(f"::{name}")}
        if len(named) != 1:
            return bare
        return f"{self._path}::{without_template_arguments(named.pop())}"

    # -- the calls ---------------------------------------------------------------------

    @cached_property
    def _typer(self) -> CppReceiverTyper:
        return CppReceiverTyper(self._pf)

    def calls(self) -> Iterator[Registration]:
        for call in self._nodes["call"]:
            line = _line(call)
            caller = self._enclosing(line)
            if caller is None:
                continue
            target = call.child_by_field_name("function")
            method = not self._in_c and target.type == "field_expression"  # as mostly in C++
            element = False
            while target is not None and target.type in _AROUND:
                element = element or target.type == "subscript_expression"
                target = _inner(target)
            if target is None:
                continue
            if target.type == "field_expression":
                field = node_text(target.child_by_field_name("field"), self._source)
                if not method or field in self._function_fields:
                    argument = target.child_by_field_name("argument")
                    struct = self._folded(
                        self._typer.type_of(line, node_text(argument, self._source))
                        if argument.type == "identifier"
                        else ""
                    )
                    key = f"{struct or '*'}.{field}"
                    yield Registration("field_call", key, line, caller.qualified_name)
            elif element and target.type == "identifier":
                name = node_text(target, self._source)
                # a parameter hides an array of the file's in its own function only
                private = not self._private.isdisjoint({(0, name), (caller.start_line, name)})
                yield Registration(
                    "list_call",
                    f"{name}[]",
                    line,
                    caller.qualified_name,
                    receiver=self._path if private else "",
                )


def _inner(node: Any) -> Any:
    """What a pair of parentheses, a `*` or a subscript is written around."""
    return node.child_by_field_name("argument") or next(iter(node.named_children), None)


def _uncast(node: Any) -> Any:
    """The value under a cast, parentheses and `&`. The grammar reads `(T)&f` as an
    operation on `T` and `(T)(f)` as a call of it."""
    while node is not None:
        if node.type == "cast_expression":
            node = node.child_by_field_name("value")
        elif node.type == "parenthesized_expression":
            node = _inner(node)
        elif node.type == "pointer_expression" and node.children[0].type == "&":
            node = _inner(node)
        elif node.children and node.children[0].type == "parenthesized_expression":
            if node.type == "call_expression":
                arguments = _items(node.child_by_field_name("arguments"))
                node = arguments[0] if len(arguments) == 1 else None
            elif node.type == "binary_expression" and node.children[1].type == "&":
                node = node.child_by_field_name("right")
            else:
                break
        else:
            break
    return node

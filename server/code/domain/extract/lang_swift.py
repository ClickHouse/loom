"""Swift: classes, structs, enums, actors, protocols, extensions, type aliases, their
members, calls, constructions and inheritance clauses.

Chunks and edges come from `lane_units`, not the stamped chunker and edge walker, so the
lane moves no stamp: a namespace gains its Swift rows by `loom code backfill --languages
swift --embed`. An `import` names a module, not a file, so the lane records no include
edges. An extension is a symbol of its own named after the type it extends, so its members
read `<scope>::Note::render` like the type's, and its conformances inherit from it; an
extension in another file keeps its own row and does not fold into the type's members.
"""

from __future__ import annotations

import functools
from typing import Any

from server.code.domain.extract import bounded_parse
from server.code.domain.extract.lane_tree import (
    KIND_FUNCTION,
    SITE_BARE,
    SITE_CALL,
    SITE_HERITAGE,
    SITE_NEW,
    SKIP,
    Frame,
    LaneWalk,
    Skip,
    squash,
)
from server.code.domain.extract.lane_units import OwnedSite, SiteRule
from server.code.domain.extract.treesitter import ParsedFile

LANG_SWIFT = "swift"

KIND_CLASS = "class"  # a class, an actor or an extension
KIND_STRUCT = "struct"
KIND_INTERFACE = "interface"  # a protocol
KIND_ENUM = "enum"
KIND_TYPE = "type"  # a typealias

# The receiver's type is unknown, so a method the caller's type defines under the same
# name is as likely a target as another type's
SITE_RULES: dict[str, SiteRule] = {
    SITE_CALL: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    SITE_BARE: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    # `Note(id: 1)` lands on the type, not on its `init`
    SITE_NEW: SiteRule("calls", frozenset({KIND_CLASS, KIND_STRUCT})),
    SITE_HERITAGE: SiteRule("inherits", frozenset({KIND_CLASS, KIND_INTERFACE})),
}
# Top-level code (`main.swift`, a script) binds from the file's own unit
# (`lane_units.bind_lane_sites`)
TOP_LEVEL_UNIT = True

# how `lane_units.span_chunks` cuts a Swift file: one chunk per bodied member, and one per
# type that holds none (an enum of cases, a protocol, a conformance-only extension)
CHUNK_OPTIONS: dict[str, Any] = {
    "comment_leaders": ("//", "/*", "*"),
    "comment_blocks": (("/*", "*/"),),
    "header_prefixes": ("import ", "@testable import "),
    "unit_kinds": frozenset({KIND_FUNCTION}),
    "leaf_kinds": frozenset({KIND_CLASS, KIND_STRUCT, KIND_INTERFACE, KIND_ENUM, KIND_TYPE}),
}

# Functions of the standard library that never name repository code: a site only as a
# call on `self` or `super`, never as a bare word. `defer { … }` parses as a call of `defer`.
_NOISE: frozenset[str] = frozenset(
    (
        "print debugPrint map compactMap flatMap filter forEach reduce sorted first contains "
        "append insert remove count description fatalError precondition assert "
        "dispatchPrecondition defer"
    ).split()
)
_OWN_RECEIVERS = frozenset({"self_expression", "super_expression"})

# a type declaration's keyword and the kind it declares
_TYPE_KINDS: dict[str, str] = {
    "class": KIND_CLASS,
    "actor": KIND_CLASS,
    "extension": KIND_CLASS,
    "struct": KIND_STRUCT,
    "enum": KIND_ENUM,
    "protocol": KIND_INTERFACE,
}
# the functions, and the name of each that has no name field of its own
_FUNCTIONS: dict[str, str] = {
    "function_declaration": "",
    "protocol_function_declaration": "",
    "init_declaration": "init",
    "deinit_declaration": "deinit",
    "subscript_declaration": "subscript",
}
# the declarations of a parameter or a local, and the field that names it: a `let` or `var`,
# an `if let`, `guard let` or `while let`, a `for` item, a `catch let`
_LOCALS: dict[str, str] = {
    "parameter": "name",
    "lambda_parameter": "name",
    "pattern": "bound_identifier",
    "if_statement": "bound_identifier",
    "guard_statement": "bound_identifier",
    "while_statement": "bound_identifier",
}


@functools.lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_swift

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_swift.language()))


def _last_type(node: Any) -> Any:
    """The identifier a written type ends in: `Note`, `Base<T>` → `Base`,
    `Foundation.NSObject` → `NSObject`; None for any other type (an array, a tuple, a
    function type)."""
    if node is None or node.type != "user_type":
        return None
    return next((c for c in reversed(node.named_children) if c.type == "type_identifier"), None)


def _after_arrow(node: Any) -> Any:
    """The type written after a declaration's own `->`: a function's return type."""
    kids = node.children
    return next((kids[i + 1] for i in range(len(kids) - 1) if kids[i].type == "->"), None)


class _SwiftWalk(LaneWalk):
    """The Swift lane's walk: a type, a protocol, an extension, a function, an
    initializer, a subscript or a computed property is a symbol; a call, a construction
    and an inheritance clause entry are sites."""

    COMMENT_TYPES = frozenset({"comment", "multiline_comment"})

    def ident(self, node: Any) -> str:
        """An identifier as declared and called: `` `default` `` is `default`."""
        return self.text(node).strip("`")

    def visit(self, node: Any, frame: Frame) -> Frame | Skip | None:
        t = node.type
        if t in ("class_declaration", "protocol_declaration"):
            return self._type(node, frame)
        if t in _FUNCTIONS:
            return self._function(node, frame, t)
        if t == "property_declaration":
            return self._property(node, frame)
        if t == "call_expression":
            self._call(node, frame)
        elif t == "constructor_expression":
            # `Box<Int>(1)`, or a generic function's explicit specialization `make<Int>()`
            name = _last_type(node.child_by_field_name("constructed_type"))
            if name is not None:
                text = self.ident(name)
                self.site(name, text, SITE_NEW if text[:1].isupper() else SITE_BARE, frame)
        elif t == "inheritance_specifier":
            name = _last_type(node.child_by_field_name("inherits_from"))
            if name is not None:
                self.site(name, self.ident(name), SITE_HERITAGE, frame)
            return SKIP
        elif t in _LOCALS:
            if self.in_body(frame):
                for local in node.children_by_field_name(_LOCALS[t]):
                    if local.type == "simple_identifier":
                        frame.locals.add(self.ident(local))
        elif t == "typealias_declaration":
            name = node.child_by_field_name("name")
            if name is not None:
                sig = f"typealias {self.ident(name)}"
                self.declare(node, self.ident(name), KIND_TYPE, frame, signature=sig)
            return SKIP
        elif t in self.COMMENT_TYPES or t == "import_declaration":
            return SKIP
        return None

    def _type(self, node: Any, frame: Frame) -> Frame | None:
        """A class, actor, struct, enum or protocol by its name; an extension by the last
        identifier of the type it extends (`extension Notes.Note` → `Note`)."""
        keyword_node = node.child_by_field_name("declaration_kind")
        keyword = keyword_node.type if keyword_node is not None else ""
        kind = _TYPE_KINDS.get(keyword)
        name = node.child_by_field_name("name")
        if keyword == "extension":
            name = _last_type(name)
        if kind is None or name is None:
            return None
        type_name = self.ident(name)
        sig = f"{keyword} {type_name}"
        return self.declare(node, type_name, kind, frame, signature=sig, doc=self.doc_above())

    def _function(self, node: Any, frame: Frame, t: str) -> Frame | None:
        """A function, initializer, deinitializer or subscript, signed by its type and
        value parameter lists; a protocol's requirement has no body."""
        name = _FUNCTIONS[t]
        if not name:
            ident = node.child_by_field_name("name")
            name = self.ident(ident) if ident is not None else ""
        if not name:
            return None
        if t == "subscript_declaration":
            body = next((c for c in node.named_children if c.type == "computed_property"), None)
        else:
            body = node.child_by_field_name("body")
        in_protocol = frame.owner >= 0 and self.symbols[frame.owner].kind == KIND_INTERFACE
        returns = _after_arrow(node)
        return self.declare(
            node,
            name,
            KIND_FUNCTION,
            frame,
            signature=self._parameters(node),
            has_body=body is not None and not in_protocol,
            return_type=squash(self.text(returns)) if returns is not None else "",
            doc=self.doc_above(),
        )

    def _parameters(self, node: Any) -> str:
        """The type parameters and the parenthesised parameters of a declaration, squashed:
        `<T>(_ x: T, for id: Int)`; '' when it has none (`deinit`)."""
        start = end = -1
        for c in node.children:
            if start < 0 and c.type in ("type_parameters", "("):
                start = c.start_byte
            elif start >= 0 and c.type == ")":
                end = c.end_byte
                break
        return squash(self.source[start:end].decode("utf-8", "replace")) if end >= 0 else ""

    def _property(self, node: Any, frame: Frame) -> Frame | None:
        """A computed property is a function; a stored one is none, and its initializer
        and observers read in the type."""
        if node.child_by_field_name("computed_value") is None:
            return None
        pattern = node.child_by_field_name("name")
        ident = pattern.child_by_field_name("bound_identifier") if pattern is not None else None
        if ident is None:
            return None
        annotation = next((c for c in node.named_children if c.type == "type_annotation"), None)
        returns = annotation.child_by_field_name("name") if annotation is not None else None
        return self.declare(
            node,
            self.ident(ident),
            KIND_FUNCTION,
            frame,
            signature="property",
            return_type=squash(self.text(returns)) if returns is not None else "",
            doc=self.doc_above(),
        )

    def _call(self, node: Any, frame: Frame) -> None:
        """The site a call names: a bare word, a member on a receiver (`a.b()`, `a?.b()`)
        or on the contextual type (`.make()`), a capitalised one a construction
        (`Note(id: 1)`, `Notes.Note(id: 1)`); a subscript (`notes[i]`) is none, and a
        library name is a site only on `self` or `super`."""
        kids = node.named_children
        if len(kids) < 2 or kids[1].type != "call_suffix":
            return
        args = kids[1].named_children
        if args and args[0].type == "value_arguments" and args[0].child(0).type == "[":
            return
        fn = kids[0]
        own = False
        if fn.type == "simple_identifier":
            name, kind = fn, SITE_BARE
        elif fn.type == "navigation_expression":
            suffix = fn.child_by_field_name("suffix")
            name = suffix.child_by_field_name("suffix") if suffix is not None else None
            receiver = fn.child_by_field_name("target")
            kind, own = SITE_CALL, receiver is not None and receiver.type in _OWN_RECEIVERS
        elif fn.type == "prefix_expression" and fn.child(0).type == ".":
            name, kind = fn.child_by_field_name("target"), SITE_CALL  # an implicit member
        else:
            return
        if name is None or name.type != "simple_identifier":
            return
        text = self.ident(name)
        if text.startswith("$"):
            return  # a closure's shorthand argument, `$0()`
        if text[:1].isupper():
            self.site(name, text, SITE_NEW, frame)
        elif text not in _NOISE or own:
            self.site(name, text, kind, frame)


def parse_swift(path: str, source: bytes) -> ParsedFile:
    """Every type, protocol, extension and function of one Swift file. The tree stays on
    the result for the sites."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_SWIFT, tree=tree, source=source)
    pf.symbols = _SwiftWalk(pf).run().symbols
    return pf


def reference_sites(pf: ParsedFile) -> list[OwnedSite]:
    """(line, name, kind, symbol) of every `call`, `bare`, `new` and `heritage` site, in
    source order, with the index in `pf.symbols` of the definition it is read in (-1 for
    top-level code): the parse's walk run again over its tree."""
    if pf.tree is None:
        return []
    return _SwiftWalk(pf).run().sites


__all__ = [
    "CHUNK_OPTIONS",
    "KIND_CLASS",
    "KIND_ENUM",
    "KIND_INTERFACE",
    "KIND_STRUCT",
    "KIND_TYPE",
    "LANG_SWIFT",
    "SITE_RULES",
    "TOP_LEVEL_UNIT",
    "parse_swift",
    "reference_sites",
]

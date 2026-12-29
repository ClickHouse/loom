"""Follow a Go boolean setting across a shared configuration and an options argument."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_selection import _locations, _ordered_anchors
from loom.pointers import DOC_WORDS, TEST_WORDS

if TYPE_CHECKING:
    from collections import Counter

    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_OMIT = (
    TEST_WORDS
    | DOC_WORDS
    | frozenset(
        """
    or not no without never except exclude excluding before after other calls caller callers
    tests methods implementations first last files docs instead neither only separate examples
    why define defined documentation definitions references declared handlers
    ignore skip replace disable remove disabled skips ignores discard
""".split()
    )
)
_TRANSFER = re.compile(r" (?:through|via|into|to|reach) ")
_FORWARD = r"(?:passed|sent|given|forwarded|supplied)"
_RECIPIENT = r"(?:(?:an?|the) )?([a-z]+) ([a-z]+)"
_OPTIONS = re.compile(rf"(?:the )?options (?:(?:{_FORWARD} )?(?:to|into)|for) ")
_EFFECT = re.compile(
    r"^(?:(?:(?:how|where) does (?:it|that|this) )?(?:affect|change|determine|influence)"
    r"|what effect does (?:it|that|this) have on) "
)
_BUDGET = 128 * 1024


class _Route(NamedTuple):
    name: str
    owner: str
    prop: str
    consumer: str
    operand: str
    verb: str


def _origin(start: str, key: str, configured: str) -> str:
    """The owner may supply the setting directly or be the source of a transfer."""
    intro = re.match(r"(?:trace|follow|track|(?:how|where)(?: does| is|'s)) ", start)
    if not intro:
        return ""
    subject, directed, owner = start[intro.end() :].partition(" from ")
    trace = intro[0] in ("trace ", "follow ", "track ")
    if configured:
        return (
            configured
            if trace and not directed and subject in ("this setting", "that setting")
            else ""
        )
    if directed:
        if not trace:
            subject = re.sub(
                rf" (?:get|flow|travel|go|carried|read|taken|{_FORWARD}|get (?:read|taken))$",
                "",
                subject,
            )
        if subject != key:
            return ""
    elif trace:
        owner = subject.removesuffix(" " + key)
        if not owner.endswith(" setting"):
            return ""
    else:
        # An active sender takes the flag as its object. Do not mistake a
        # different verb (e.g. removing the setting) for a transfer.
        owner = re.sub(rf" (?:pass|send|forward|supply) {key}$", "", subject)
        if owner == subject:
            owner = subject.removesuffix(f" {key} setting")
            if owner == subject:
                return ""
    found = re.fullmatch(r"(?:(?:an?|the) )?([a-z]+)(?:'s)?(?: setting)?", owner)
    return found[1] if found else ""


def _transfer(text: str, key: str, configured: str) -> tuple[str, str, str, str] | None:
    parts = _TRANSFER.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    origin = re.sub(rf" and {_FORWARD}$", "", parts[0])
    if not (owner := _origin(origin, key, configured)):
        return None
    dest = parts[1]
    if options := _OPTIONS.match(dest):
        dest = dest[options.end() :]
        recipient = re.match(_RECIPIENT, dest)
    else:
        recipient = re.match(rf"{_RECIPIENT}(?:'s)? options\b", dest) or re.match(
            rf"(?:the )?options (?:that )?{_RECIPIENT} (?:receives|gets)\b", dest
        )
    if not recipient:
        return None
    tail = dest[recipient.end() :]
    if tail and not tail.startswith(" to "):
        return None
    return owner, recipient[1], recipient[2], tail.removeprefix(" to ")


def _selection(text: str, prop: str, consumer: str) -> tuple[str, str] | None:
    """The selected property must belong to the named input at the requested stage."""
    stage = re.search(r" (?:at ([a-z]+) time|when ([a-z]+)ing)$", text)
    if not stage:
        return None
    subject = text[: stage.start()]
    picks = (
        rf"(?:it|the {consumer})(?: (?:chooses|selects|uses|picks)"
        rf"|(?: is|'s) (?:choosing|selecting|using|picking))"
    )
    subject = re.sub(
        rf"^(?:(?:(?:the|its) )?(?:choice|selection) of|choosing|selecting|using"
        rf"|which|what|(?:(?:show(?: me| us)?|explain) )?how(?: is|'s| {picks})) ",
        "",
        _EFFECT.sub("", subject),
    )
    subject = re.sub(
        rf" (?:(?:that )?{picks}|does it (?:choose|select|use)"
        r"|(?:(?:is|gets) )?(?:chosen|selected|used))$",
        "",
        subject,
    )
    obj = re.fullmatch(rf"(?:(?:the|an?) )?([a-z]+) {prop}", subject)
    return (obj[1], stage[1] or stage[2]) if obj else None


def _preservation(report: str, key: str, prop: str) -> str:
    """Keep the modifier of the item being preserved, never an unrelated mention."""
    if key in report.split() and not report.startswith(f"how does {key} "):
        return ""
    item = r"(?:(?:an?|the) )?([a-z]+) [a-z]+"
    if contains := re.fullmatch(
        rf"(?:a|an|the|my|our) {prop} (?:can )?(?:contains?|includes?) {item}", report
    ):
        return contains[1]
    pieces = re.split(r" (?:in|inside|within|part of) ", report)
    if len(pieces) != 2 or not re.fullmatch(
        rf"(?:a|one|the|a single|the same) {prop}(?: variable)?", pieces[1]
    ):
        return ""
    need = re.match(
        rf"(?:how does {key}(?: let (?:me|us))?|(?:i|we) (?:need|want|expect)) ", pieces[0]
    )
    body = pieces[0][need.end() :] if need else pieces[0]
    if (need or body.startswith("to ")) and (
        active := re.fullmatch(rf"(?:to )?(?:keep|retain|preserve|allow) {item}", body)
    ):
        return active[1]
    if key in report.split():
        return ""
    passive = (
        r"(?:to stay|to remain|kept|preserved)"
        if need
        else r"(?:must|should|needs? to) (?:stay|remain)"
    )
    kept = re.fullmatch(rf"{item} {passive}", body)
    return kept[1] if kept else ""


def _request(query: str) -> tuple[_Route, str] | None:
    parts = sentences(query)
    if not parts or _OMIT.intersection(re.findall("[a-z]+", query.lower())):
        return None
    anchors = _ordered_anchors(query)
    if len(anchors) != 1 or not anchors[0].isidentifier():
        return None
    name, key = anchors[0], anchors[0].lower()
    # The roles below use lowercase. A second spelling in a data slot
    # would let the exact identifier supply the wrong role.
    if query.lower().count(key) != 1:
        return None
    clauses = [
        clause
        for sentence in parts
        for clause in re.split(rf",? and (?!{_FORWARD} )", sentence.action.lower())
    ]
    if len(clauses) > 3:
        return None
    # A demonstrative can refer back to a setter on an explicit owner.
    # Keep any stated purpose for the same property and modifier checks.
    configured = ""
    if setup := re.fullmatch(
        rf"(?:(to [^,]+), )?(?:i|we) (?:set|enable) {key} on (?:the |an? )?([a-z]+)", clauses[0]
    ):
        configured = setup[2]
        clauses[:1] = [setup[1]] if setup[1] else []
    for i, clause in enumerate(clauses):
        if not (flow := _transfer(clause, key, configured)):
            continue
        owner, prop, consumer, end = flow
        choice = _selection(end, prop, consumer) if end else None
        if end and not choice:
            return None
        modifier = ""
        for other in clauses[:i] + clauses[i + 1 :]:
            if not choice and (selected := _selection(other, prop, consumer)):
                choice = selected
            elif modifier or not (modifier := _preservation(other, key, prop)):
                return None
        if choice:
            return _Route(name, owner, prop, consumer, *choice), modifier
    return None


# Go retains historical OS and architecture names in filename matching.
_PLATFORM = frozenset(
    "aix android darwin dragonfly freebsd hurd illumos ios js linux nacl netbsd openbsd plan9 "
    "solaris wasip1 windows zos 386 amd64 amd64p32 arm armbe arm64 arm64be loong64 mips mipsle "
    "mips64 mips64le mips64p32 mips64p32le ppc ppc64 ppc64le riscv riscv64 s390 s390x sparc "
    "sparc64 wasm".split()
)


def _constrained(path: str) -> bool:
    name = path.rpartition("/")[2]
    prefix = name.partition(".")[0].removesuffix("_test")
    return name.startswith((".", "_")) or ("_" in prefix and prefix.rpartition("_")[2] in _PLATFORM)


def go_variants(sources: Mapping[str, str]) -> frozenset[str]:
    """Names in build-specific files can compete, but cannot establish a match."""
    return frozenset(
        path
        for path, source in sources.items()
        if _constrained(path) or re.search(r"//[^\S\n]*(?:go:build|\+build)\b", source)
    )


def go_package(catalog: FileCatalog) -> bool:
    modules = catalog._modules
    return (
        1 <= len(modules) <= 32
        and all(m.path.endswith(".go") for m in modules)
        and sum(m.size_bytes or 0 for m in modules) <= _BUDGET
        and len({m.path.rpartition("/")[0] for m in modules}) == 1
    )


def _candidate(catalog: FileCatalog) -> bool:
    return (
        len(catalog._modules) >= 3
        and go_package(catalog)
        and any(link.kind == "inherits" for link in catalog._links)
        and any(link.kind == "calls" for link in catalog._links)
    )


def _parser() -> Parser | None:
    try:
        import tree_sitter_go
        from tree_sitter import Language, Parser

        return Parser(Language(tree_sitter_go.language()))
    except (ImportError, OSError, TypeError, ValueError):
        return None


def can_follow(catalog: FileCatalog, query: str) -> bool:
    return bool(
        (req := _request(query))
        and _candidate(catalog)
        and len(catalog._owners.get(req[0].name, ())) == 1
        and _parser() is not None
    )


def _key(route: _Route, digest: Callable[[str], bytes]) -> bytes:
    return digest("|".join(route))


class OptionProof(NamedTuple):
    paths: tuple[str, ...]
    modifier: bytes


def option_paths(
    query: str, proofs: Mapping[bytes, OptionProof], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not (req := _request(query)) or not (proof := proofs.get(_key(req[0], digest))):
        return ()
    if req[1] and proof.modifier != digest(req[1]):
        return ()
    return _locations(query, proof.paths)


def _text(n: Node | None) -> str:
    return (n.text or b"").decode() if n else ""


def _child(n: Node, field: str) -> str:
    return _text(n.child_by_field_name(field))


def _items(n: Node | None) -> list[Node]:
    return [item for item in n.named_children if not item.is_extra] if n else []


def _body(n: Node, field: str = "body") -> list[Node]:
    block = _items(n.child_by_field_name(field))
    return _items(block[0]) if len(block) == 1 and block[0].type == "statement_list" else []


def _receiver(n: Node) -> tuple[str, str]:
    m = re.fullmatch(r"\((\w+) \*(\w+)\)", _child(n, "receiver"))
    return (m[1], m[2]) if m else ("", "")


class _Decl(NamedTuple):
    row: _Declaration
    node: Node


def _conditional_import(spec: Node) -> bool:
    # Go unquotes paths and discards carriage returns in raw strings.
    # Treat escaped paths as unresolved instead of decoding Go literals.
    path = _child(spec, "path")
    return not path or "\\" in path or path[1:-1].replace("\r", "") == "C"


def _receiver_type(node: Node) -> str:
    """Count competing methods regardless of the spelling of the receiver."""
    params = _items(node.child_by_field_name("receiver"))
    part = params[0].child_by_field_name("type") if len(params) == 1 else None
    while part and part.type in ("pointer_type", "parenthesized_type"):
        parts = _items(part)
        part = parts[0] if len(parts) == 1 else None
    if part and part.type == "generic_type":
        part = part.child_by_field_name("type")
    return _text(part) if part and part.type == "type_identifier" else ""


def _method_owner(node: Node, variants: bool, parameters: Counter[tuple[str, str]] | None) -> str:
    owner = _receiver_type(node) if variants else _receiver(node)[1]
    # Even an unverified method can make a parameter name ambiguous.
    if owner and parameters is not None:
        parameters.update(
            (owner, _text(arg))
            for param in _items(node.child_by_field_name("parameters"))
            for arg in param.children_by_field_name("name")
        )
    return owner


def _decls(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    parser: Parser,
    variants: frozenset[str] | None,
    builtins: tuple[str, ...],
    method_parameters: Counter[tuple[str, str]] | None,
    visit_declaration: Callable[[Node], None] | None,
) -> dict[str, _Decl]:
    """Verify the indexed scope and byte-derived line span of every participant."""
    result: dict[str, _Decl] = {}
    package = ""
    seen = set()
    aliases: set[str] = set()
    for path, source in sources.items():
        if variants is None and (
            path.rpartition("/")[2].startswith(".")
            or "_" in path.rpartition("/")[2]
            or re.search(r"//[ \t]*(?:go:build|\+build)\b", source)
            or re.search(r"\bappend\b(?!\s*\()|\bfunc\s+append\b", source)
        ):
            return {}
        root = parser.parse(source.encode()).root_node
        if root.has_error or root.descendant_count > 30000:
            return {}
        if builtins and (
            _rebound(root, *builtins) or any(spec.startswith(".") for spec in _imports(root))
        ):
            return {}
        items = _items(root)
        if not items or items[0].type != "package_clause":
            return {}
        package = package or _text(items[0])
        if package != _text(items[0]):
            return {}
        # Importing C imposes the cgo build constraint without a build tag.
        conditional = variants is not None and (
            path in variants
            or any(
                _conditional_import(spec)
                for child in items
                if child.type == "import_declaration"
                for spec in _nodes(child, "import_spec")
            )
        )
        for node in items[1:]:
            if visit_declaration is not None:
                visit_declaration(node)
            if node.type == "type_declaration":
                specs = _items(node)
                aliases.update(_child(x, "name") for x in specs if x.type == "type_alias")
                if len(specs) != 1:
                    # A group cannot verify an individual span, but each
                    # member can compete with a declaration in another file.
                    if variants is not None:
                        for spec in specs:
                            name = _child(spec, "name")
                            seen.add(name)
                            result.pop(name, None)
                    continue
                name = _child(specs[0], "name")
                kind = "struct"
            elif node.type in ("method_declaration", "function_declaration"):
                name = _child(node, "name")
                kind = "function"
            else:
                continue
            owner = ""
            if node.type == "method_declaration":
                owner = _method_owner(node, variants is not None, method_parameters)
                if not owner:
                    if variants is not None:
                        return {}
                    continue
            tail = owner + "::" + name if owner else name
            if tail in seen:
                if variants is None:
                    return {}
                result.pop(tail, None)
                continue
            seen.add(tail)
            # A platform-specific declaration can make a name ambiguous, but
            # cannot supply evidence about a build whose target is unknown.
            if conditional:
                continue
            for row in catalog._owners.get(name, ()):
                if (
                    row.tier == "treesitter"
                    and row.kind == kind
                    and row.path == path
                    and row.qualified.partition("::")[2] == tail
                    and row.qualified.partition("::")[0].rpartition(".")[2] == package.split()[-1]
                    and (row.start, row.end) == (node.start_point.row + 1, node.end_point.row + 1)
                    and node.end_byte - node.start_byte <= 16384
                ):
                    if tail in result:
                        return {}
                    result[tail] = _Decl(row, node)
    # An alias can introduce methods on a different receiver, including in a
    # file visited earlier. Resolving aliases needs the target build.
    if variants is not None and any(k.partition("::")[0] in aliases for k in seen if "::" in k):
        return {}
    return result


GoLoader = Callable[[], dict[str, _Decl]]


def go_loader(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    *,
    variants: frozenset[str] | None = None,
    builtins: tuple[str, ...] = (),
    method_parameters: Counter[tuple[str, str]] | None = None,
    visit_declaration: Callable[[Node], None] | None = None,
) -> GoLoader:
    """Share verified declarations while building the index. Keep no trees in the catalog.

    Supplying the package's variant paths selects only unique, unconditional declarations,
    including methods on values. Otherwise require the entire package to be unambiguous.
    The visitor sees top-level declarations before filtering, including unverified competitors.
    """

    @cache
    def load() -> dict[str, _Decl]:
        if not (parser := _parser()):
            return {}
        return _decls(
            catalog, sources, parser, variants, builtins, method_parameters, visit_declaration
        )

    return load


def _nodes(node: Node, *kinds: str) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in kinds:
            yield current
        stack.extend(_items(current))


def _rebound(scope: Node | None, *names: str) -> bool:
    """Decline if a local declaration or assignment could change a tracked binding."""
    if not scope:
        return True
    tracked = frozenset(names)
    for ident in _nodes(scope, "identifier", "type_identifier"):
        if _text(ident) not in tracked or not (parent := ident.parent):
            continue
        if ident in parent.children_by_field_name("name"):
            return True
        # Parentheses preserve the assignment target. An escaped address
        # lets a later write replace it without mentioning the name.
        while parent.type == "parenthesized_expression" and parent.parent:
            parent = parent.parent
        if parent.type == "unary_expression" and _child(parent, "operator") == "&":
            return True
        if parent.type == "expression_list" and (statement := parent.parent):
            if parent in (
                statement.child_by_field_name("left"),
                statement.child_by_field_name("alias"),
            ):
                return True
    return False


def _imports(root: Node | None) -> set[str]:
    return {
        _text(spec)
        for child in _items(root)
        if child.type == "import_declaration"
        for spec in _nodes(child, "import_spec")
    }


def _fields(decl: _Decl) -> dict[str, str]:
    """Use the empty key for one unqualified, embedded value."""
    typed = _items(decl.node)[0].child_by_field_name("type")
    if not typed or typed.type != "struct_type" or not _items(typed):
        return {}
    result = {}
    for item in _items(_items(typed)[0]):
        name = _child(item, "name")
        if name in result or len(item.children_by_field_name("name")) > 1:
            return {}
        result[name] = _child(item, "type") if name else _text(item)
    return result


def _keyed(n: Node | None) -> dict[str, str]:
    if not n or n.type != "composite_literal":
        return {}
    result = {}
    for pair in _items(n.child_by_field_name("body")):
        key = _child(pair, "key")
        if not key.isidentifier() or key in result:
            return {}
        result[key] = _child(pair, "value")
    return result


def _escapes(steps: list[Node], name: str, allowed: set[str]) -> bool:
    """Allow sibling fields but never whole values, method values or the tracked field."""
    stack = steps.copy()
    while stack:
        n = stack.pop()
        if n.type == "identifier" and _text(n) == name:
            p = n.parent
            if not p or p.type != "selector_expression" or _child(p, "field") not in allowed:
                return True
        stack.extend(_items(n))
    return False


def _simple(values: dict[str, str], except_key: str) -> bool:
    return all(
        key == except_key or re.fullmatch(r"\w+(?:\.\w+)*", value) for key, value in values.items()
    )


def _copies(
    decls: dict[str, _Decl], expr: str, owner: str, field: str, receiver: str, path: str
) -> bool:
    source = receiver + "." + owner
    if expr == source:
        return True
    if not (m := re.fullmatch(rf"(\w+)\({re.escape(source)}\)", expr)):
        return False
    fn = decls.get(m[1])
    if not fn or fn.row.path != path or _child(fn.node, "result") != owner:
        return False
    param = re.fullmatch(rf"\((\w+) {owner}\)", _child(fn.node, "parameters"))
    steps = _body(fn.node)
    if not param or len(steps) < 2 or steps[0].type != "short_var_declaration":
        return False
    dest = _child(steps[0], "left")
    return (
        dest.isidentifier()
        and _child(steps[0], "right") == param[1]
        and _text(steps[-1]) == "return " + dest
        and _stays_live(steps[1:-1])
        and not _escapes(steps[1:-1], dest, set(_fields(decls[owner])) - {field})
        and not re.search(r"\breturn\b", "\n".join(map(_text, steps[1:-1])))
    )


def _factory(
    decls: dict[str, _Decl], source: _Decl, bridge: _Decl, config: str, field: str
) -> bool:
    """A receiver must actually pass its shared value to the next owner."""
    sender = source.row.name
    dest = bridge.row.name
    for fn in decls.values():
        recv, cls = _receiver(fn.node)
        if (
            cls != sender
            or fn.row.path != source.row.path
            or _child(fn.node, "result") != "*" + dest
        ):
            continue
        steps = _body(fn.node)
        if (
            len(steps) not in (2, 3)
            or steps[0].type != "short_var_declaration"
            or _child(fn.node, "parameters") != "()"
        ):
            continue
        name = _child(steps[0], "left")
        values = _items(steps[0].child_by_field_name("right"))
        if not name.isidentifier() or len(values) != 1 or _text(steps[-1]) != "return " + name:
            continue
        if len(steps) == 3 and not _appends(steps[1], recv, name):
            continue
        literal = values[0].child_by_field_name("operand")
        if (
            literal
            and _child(literal, "type") == dest
            and _simple(_keyed(literal), config)
            and _copies(
                decls, _keyed(literal).get(config, ""), config, field, recv, source.row.path
            )
        ):
            return True
    return False


def _appends(n: Node, recv: str, name: str) -> bool:
    return bool(re.fullmatch(rf"{recv}\.(\w+) = append\({recv}\.\1, {name}\)", _text(n)))


def _stores(decls: dict[str, _Decl], n: Node, bridge: _Decl, recv: str, name: str) -> bool:
    """Require append itself or a method that appends the parameter to this receiver."""
    if _appends(n, recv, name):
        return True
    call = re.fullmatch(rf"{recv}\.(\w+)\({name}\)", _text(n))
    if (
        not call
        or not (fn := decls.get(bridge.row.name + "::" + call[1]))
        or fn.row.path != bridge.row.path
    ):
        return False
    local, _ = _receiver(fn.node)
    params = _items(fn.node.child_by_field_name("parameters"))
    steps = _body(fn.node)
    if len(params) != 1 or not local or len(steps) != 2 or _text(steps[1]) != "return " + local:
        return False
    value = _child(params[0], "name")
    if not value or value == "append" or local == "append":
        return False
    step = steps[0]
    if step.type == "if_statement":
        body = _body(step, "consequence")
        if (
            len(body) != 1
            or not re.fullmatch(rf"{local}\.\w+ == nil", _child(step, "condition"))
            or step.child_by_field_name("alternative")
            or step.child_by_field_name("initializer")
        ):
            return False
        step = body[0]
    return _appends(step, local, value)


class _Option(NamedTuple):
    name: str
    position: int
    arity: int
    owner: str
    slot: str


def _constructed(decls: dict[str, _Decl], fn: _Decl) -> tuple[_Decl, dict[str, str]] | None:
    result = re.fullmatch(r"\(\*(\w+), error\)", _child(fn.node, "result"))
    if not result or not (obj := decls.get(result[1])) or obj.row.path != fn.row.path:
        return None
    steps = _body(fn.node)
    if not steps or steps[-1].type != "return_statement":
        return None
    vals = _items(_items(steps[-1])[0]) if _items(steps[-1]) else []
    if len(vals) != 2 or _text(vals[-1]) != "nil":
        return None
    lit = vals[0].child_by_field_name("operand")
    if not lit or _child(lit, "type") != result[1]:
        return None
    if not _stays_live(steps[:-1]) or any(
        re.search(r"\breturn\b(?!\s+nil\s*,(?!\s*nil\b))", _text(n)) for n in steps[:-1]
    ):
        return None
    return obj, _keyed(lit)


def _constructor(decls: dict[str, _Decl], fn: _Decl, field: str) -> _Option | None:
    if not (created := _constructed(decls, fn)):
        return None
    obj, carried = created
    steps = _body(fn.node)
    params = _items(fn.node.child_by_field_name("parameters"))
    found = []
    for i, param in enumerate(params):
        if len(param.children_by_field_name("name")) != 1:
            return None
        arg, typ = _child(param, "name"), _child(param, "type")
        if (
            not typ.lower().endswith("options")
            or not (opts := decls.get(typ))
            or opts.row.path != fn.row.path
            or _fields(opts).get(field) != "bool"
            or _escapes(steps[:-1], arg, set(_fields(opts)) - {field})
        ):
            continue
        for slot, value in carried.items():
            if (
                value == arg
                and _fields(obj).get(slot) == typ
                and all(
                    k == slot
                    or re.fullmatch(r"\w+(?:\.\w+(?:\(\))?)?", expr)
                    and expr.partition(".")[0] != arg
                    for k, expr in carried.items()
                )
            ):
                found.append(_Option(typ, i, len(params), obj.row.name, slot))
    return found[0] if len(found) == 1 else None


def _stays_live(steps: list[Node]) -> bool:
    """Reject straight-line exits. Allow range iteration and bounded counter loops."""
    for n in steps:
        if n.type in (
            "return_statement",
            "goto_statement",
            "block",
            "labeled_statement",
            "expression_switch_statement",
            "select_statement",
        ):
            return False
        if n.type == "for_statement" and not _finite_loop(n):
            return False
        if n.type == "expression_statement" and any(
            _child(expr, "function") == "panic" for expr in _items(n)
        ):
            return False
        if re.search(r"\b(?:if\s+[!(\s]*(?:true|false)\b|goto\b|for\s*\{)", _text(n)):
            return False
        if n.type == "if_statement":
            if re.fullmatch(r"(\w+(?:\.\w+)*)\s*(?:==|!=)\s*\1", _child(n, "condition")):
                return False
            if other := n.child_by_field_name("alternative"):
                if re.search(r"\b(?:return|panic)\b", _child(n, "consequence")) and re.search(
                    r"\b(?:return|panic)\b", _text(other)
                ):
                    return False
    return True


def _finite_loop(node: Node) -> bool:
    items = _items(node)
    if len(items) != 2:
        return False
    clause = items[0]
    return clause.type == "range_clause" or bool(
        clause.type == "for_clause"
        and re.fullmatch(r"(\w+) := 0; \1 < len\(\w+\); \1(?:\+\+| \+= [1-9]\d*)", _text(clause))
    )


def _preserves(steps: list[Node], recv: str, out: str, err: str, fields: dict[str, str]) -> bool:
    """Before the final append, allow validation and direct storage in the receiver."""
    pending = steps.copy()
    while pending:
        n = pending.pop()
        if n.type == "if_statement":
            condition = _child(n, "condition")
            if init := n.child_by_field_name("initializer"):
                body = _body(n, "consequence")
                if (
                    condition != f"{err} != nil"
                    or n.child_by_field_name("alternative")
                    or len(body) != 1
                    or _text(body[0]) != f"return {err}"
                    or not (
                        validation := re.fullmatch(
                            rf"{err} = \w+\({out}\.(\w+)(?:, (?!{out}\b)\w+(?:\.\w+)*\.\1)?\)",
                            _text(init),
                        )
                    )
                    # A method value or a pointer can mutate the stored options.
                    or not re.fullmatch(
                        r"(?:\[\])?(?:string|bool|u?int(?:8|16|32|64)?)",
                        fields.get(validation[1], ""),
                    )
                ):
                    return False
                continue
            if not re.fullmatch(
                rf"(?!{out}\b|{err}\b|nil\b)\w+(?:\.\w+)* (?:==|!=) (?!{out}\b|{err}\b)\w+",
                condition,
            ):
                return False
            pending.extend(_body(n, "consequence"))
            if other := n.child_by_field_name("alternative"):
                pending.append(other)
        elif n.type in ("block", "statement_list"):
            pending.extend(_items(n))
        elif n.type == "for_statement" and _finite_loop(n):
            clause = _items(n)[0]
            if clause.type != "range_clause" or not re.fullmatch(
                rf"_, (?!{out}\b|{err}\b|{recv}\b)\w+ := range {recv}(?:\.\w+)+", _text(clause)
            ):
                return False
            pending.extend(_body(n))
        elif n.type == "assignment_statement":
            target = _child(n, "left")
            if not re.fullmatch(rf"{recv}(?:\.\w+)+", target) or _text(n) not in (
                f"{target} = {out}",
                f"{target} = append({target}, {out})",
            ):
                return False
        else:
            return False
    return True


def _stored_call(
    decls: dict[str, _Decl], bridge: _Decl, method: Node, fn: str, owner: _Decl
) -> tuple[list[Node], list[Node]] | None:
    """Find the arguments of a constructor whose checked result reaches the receiver."""
    recv, _ = _receiver(method)
    steps = _body(method)
    if not recv or len(re.findall(rf"\b{fn}\b", _text(method))) != 1:
        return None
    for i, step in enumerate(steps):
        if step.type != "short_var_declaration":
            continue
        values = _items(step.child_by_field_name("right"))
        if len(values) != 1 or _child(values[0], "function") != fn:
            continue
        args = _items(values[0].child_by_field_name("arguments"))
        left = _items(step.child_by_field_name("left"))
        if len(left) != 2:
            return None
        out, err = map(_text, left)
        after = steps[i + 1 :]
        if (
            not out.isidentifier()
            or out in ("_", "append", recv, err)
            or len(after) < 3
            or _text(after[-1]) != "return nil"
            or " ".join(_text(after[0]).split()) != f"if {err} != nil {{ return {err} }}"
            or not _stores(decls, after[-2], bridge, recv, out)
        ):
            return None
        if _stays_live(steps[:i]) and _preserves(after[1:-2], recv, out, err, _fields(owner)):
            return args, steps[:i]
        return None
    return None


def _forwards(
    decls: dict[str, _Decl],
    bridge: _Decl,
    config: _Decl,
    method: Node,
    fn: str,
    target: _Option,
    field: str,
) -> bool:
    """Bind the keyed literal at the actual parameter position, then require use of the result."""
    if not (call := _stored_call(decls, bridge, method, fn, decls[target.owner])):
        return False
    args, before = call
    recv, _ = _receiver(method)
    if len(args) != target.arity or _child(args[target.position], "type") != target.name:
        return False
    literal = _keyed(args[target.position])
    siblings = set(_fields(config)) | set(_fields(bridge))
    return (
        literal.get(field) == recv + "." + field
        and _simple(literal, field)
        and all(k == target.position or _text(v).isidentifier() for k, v in enumerate(args))
        and not _escapes(before, recv, siblings - {field})
    )


def _choice(n: Node, option: _Option, field: str) -> tuple[str, str, str, str] | None:
    """The flag switches one input property to a derived value before its use."""
    recv, owner = _receiver(n)
    steps = _body(n)
    if not recv or owner != option.owner or len(steps) < 3:
        return None
    assignment, branch, result = steps[-3:]
    if (
        assignment.type != "short_var_declaration"
        or branch.type != "if_statement"
        or _child(branch, "condition") != f"{recv}.{option.slot}.{field}"
        or branch.child_by_field_name("alternative")
        or branch.child_by_field_name("initializer")
        or result.type != "return_statement"
    ):
        return None
    name = _child(assignment, "left")
    origin = _child(assignment, "right")
    if not name.isidentifier() or not re.fullmatch(r"\w+(?:\.\w+)+", origin):
        return None
    operand = origin.partition(".")[0]
    leaf = origin.rpartition(".")[2]
    params = _items(n.child_by_field_name("parameters"))
    types = [_child(p, "type") for p in params if _child(p, "name") == operand]
    if len(types) != 1 or not re.fullmatch(r"\*?(?:\w+\.)?\w+", types[0]):
        return None
    if any(
        s.type != "if_statement"
        or s.child_by_field_name("initializer")
        or s.child_by_field_name("alternative")
        or not re.fullmatch(rf"{recv}\.\w+ == \w+", _child(s, "condition"))
        or not (early := _body(s, "consequence"))
        or early[-1].type != "return_statement"
        for s in steps[:-3]
    ) or re.search(
        rf"\b(?:{recv}|{operand})\s*(?:\.\s*{option.slot}\b|:?=[^=])",
        "\n".join(map(_text, steps[:-3])),
    ):
        return None
    update = _body(branch, "consequence")
    if (
        len(update) != 1
        or update[0].type != "assignment_statement"
        or _child(update[0], "left") != name
        or _child(update[0], "operator") != "="
        or not re.fullmatch(
            re.escape(origin.rpartition(".")[0]) + rf"\.\w+{leaf}\(\)", _child(update[0], "right")
        )
        or not re.fullmatch(rf"return \w+(?:\.\w+)*\({name}\)", _text(result))
    ):
        return None
    modifier = _child(update[0], "right").rpartition(".")[2].removesuffix(leaf + "()").lower()
    return (
        _child(n, "name").lower(),
        types[0].lstrip("*").rpartition(".")[2].lower(),
        leaf.lower(),
        modifier,
    )


def _setters(decls: dict[str, _Decl]) -> list[tuple[_Decl, _Decl, str]]:
    found = []
    for setter in decls.values():
        n = setter.node
        if n.type != "method_declaration" or _child(n, "parameters") != "()":
            continue
        recv, cls = _receiver(n)
        field = setter.row.name[0].lower() + setter.row.name[1:]
        steps = _body(n)
        host = decls.get(cls)
        if (
            host
            and host.row.path == setter.row.path
            and host.row.kind == "struct"
            and _child(n, "result") == "*" + cls
            and len(steps) == 2
            and _text(steps[0]) == f"{recv}.{field} = true"
            and _text(steps[1]) == "return " + recv
        ):
            found.append((host, setter, field))
    return found


def _route(
    decls: dict[str, _Decl], inherit: Link, call: Link, host: _Decl, field: str
) -> tuple[str, str, str, str] | None:
    bridge = decls.get(inherit.caller.name)
    config = decls.get(inherit.target.name)
    caller = decls.get(call.caller.qualified.partition("::")[2])
    ctor = decls.get(call.target.name)
    if (
        not bridge
        or not config
        or not ctor
        or not caller
        or (bridge.row, config.row, caller.row, ctor.row)
        != (inherit.caller, inherit.target, call.caller, call.target)
        or _receiver(caller.node)[1] != bridge.row.name
        or host.row.path != config.row.path
        or bridge.row.path != caller.row.path
        or len({host.row.path, caller.row.path, ctor.row.path}) != 3
        or _fields(config).get(field) != "bool"
    ):
        return None
    for decl in (host, bridge):
        fields = _fields(decl)
        if fields.get("") != config.row.name or field in fields:
            return None
    if (
        not _factory(decls, host, bridge, config.row.name, field)
        or not (opt := _constructor(decls, ctor, field))
        or not _forwards(decls, bridge, config, caller.node, ctor.row.name, opt, field)
    ):
        return None
    choices = [
        c
        for method in decls.values()
        if method.row.path == ctor.row.path
        and method.node.type == "method_declaration"
        and (c := _choice(method.node, opt, field))
    ]
    return choices[0] if len(choices) == 1 else None


def option_routes(
    catalog: FileCatalog, load: GoLoader, digest: Callable[[str], bytes]
) -> dict[bytes, OptionProof]:
    """Bind one inheritance edge and one call through the file that assembles the options."""
    if not _candidate(catalog):
        return {}
    decls = load()
    setters = _setters(decls)
    if not setters:
        return {}
    proof: dict[bytes, OptionProof] = {}
    inherits = {link.caller.qualified: link for link in catalog._links if link.kind == "inherits"}
    left = 32
    for call in catalog._links:
        if call.kind != "calls" or not (
            inherit := inherits.get(call.caller.qualified.rpartition("::")[0])
        ):
            continue
        for host, setter, field in setters:
            left -= 1
            if left < 0:
                return {}
            if len(catalog._owners.get(setter.row.name, ())) != 1:
                continue
            if found := _route(decls, inherit, call, host, field):
                verb, operand, prop, modifier = found
                req = _Route(
                    setter.row.name, host.row.name.lower(), prop, verb + "er", operand, verb
                )
                key = _key(req, digest)
                paths = host.row.path, call.caller.path, call.target.path
                proof[key] = OptionProof(paths if key not in proof else (), digest(modifier))
    return proof

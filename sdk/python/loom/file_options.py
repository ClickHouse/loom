"""Follow a Go boolean setting across a shared configuration and an options argument."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_selection import _locations, _ordered_anchors
from loom.pointers import DOC_WORDS, TEST_WORDS

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_OMIT = (
    TEST_WORDS
    | DOC_WORDS
    | frozenset(
        """
    and or not no without never except exclude excluding before after other calls caller callers
    tests methods implementations first last files docs instead neither only separate examples
    why define defined documentation definitions references declared handlers
    ignore skip replace disable remove disabled skips ignores discard
""".split()
    )
)
_GLUE = frozenset(
    """
    a an the to of its it from for is passed passing into on in at which that how
    choice choose chooses choosing select selects selected selection time use uses used
""".split()
)
_BUDGET = 128 * 1024


class _Route(NamedTuple):
    name: str
    start: frozenset[str]
    via: frozenset[str]
    end: frozenset[str]


def _request(query: str) -> _Route | None:
    if (
        len(query) > 256
        or not re.fullmatch(r"[a-zA-Z0-9_ ,?.']+", query)
        or _OMIT.intersection(re.findall("[a-z]+", query.lower()))
    ):
        return None
    anchors = _ordered_anchors(query)
    if len(anchors) != 1 or not anchors[0].isidentifier() or query.count(anchors[0]) != 1:
        return None
    name = anchors[0]
    # The setter can appear in the symptom or the trace. Keep the direction
    # and the requested choice separate from the destination of the options.
    parts = re.split(r"\b(?:trace|follow) ", query.rstrip(".?"), flags=re.I)
    if len(parts) != 2:
        return None
    report, trace = parts
    if report and (
        not re.fullmatch(r"[a-zA-Z0-9_ ,]+[?.] ", report)
        or ("?" in report and not report.lower().startswith("how does " + name.lower() + " "))
        or (name in report and "?" not in report)
    ):
        return None
    if name not in report and not trace.startswith(name + " "):
        return None
    start, through, rest = trace.replace(name, "").lower().partition(" through ")
    middle, to, end = rest.rpartition(" to ")
    if not through or not to or not re.fullmatch(r"[a-z ']+", start + middle + end):
        return None

    def terms(fragment: str) -> frozenset[str]:
        return frozenset(fragment.replace("'s ", " ").split()) - _GLUE

    first, via, last = terms(start), terms(middle), terms(end)
    if "setting" not in first or "options" not in via or not last:
        return None
    if report and not (
        via & last & set(report.lower().replace(name.lower(), "").rstrip(".? ").split())
    ):
        return None
    return _Route(name, first - {"setting"}, via - {"options"}, last)


def _candidate(catalog: FileCatalog) -> bool:
    modules = catalog._modules
    return (
        3 <= len(modules) <= 32
        and all(m.path.endswith(".go") for m in modules)
        and sum(m.size_bytes or 0 for m in modules) <= _BUDGET
        and len({m.path.rpartition("/")[0] for m in modules}) == 1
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
        and len(catalog._owners.get(req.name, ())) == 1
        and _parser() is not None
    )


def _key(route: _Route, digest: Callable[[str], bytes]) -> bytes:
    return digest("|".join((route.name, *(" ".join(sorted(part)) for part in route[1:]))))


class OptionProof(NamedTuple):
    paths: tuple[str, ...]
    modifier: bytes


def option_paths(
    query: str, proofs: Mapping[bytes, OptionProof], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not (req := _request(query)) or not (proof := proofs.get(_key(req, digest))):
        return ()
    report = re.split(r"\b(?:trace|follow) ", query, maxsplit=1, flags=re.I)[0]
    if report and proof.modifier not in {digest(w) for w in re.findall(r"[a-z]+", report.lower())}:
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


def _decls(catalog: FileCatalog, sources: Mapping[str, str], parser: Parser) -> dict[str, _Decl]:
    """Verify the indexed scope and byte-derived line span of every participant."""
    result = {}
    package = ""
    seen = set()
    for path, source in sources.items():
        if (
            path.rpartition("/")[2].startswith(".")
            or "_" in path.rpartition("/")[2]
            or re.search(r"//[ \t]*(?:go:build|\+build)\b", source)
            or re.search(r"\bappend\b(?!\s*\()|\bfunc\s+append\b", source)
        ):
            return {}
        root = parser.parse(source.encode()).root_node
        if root.has_error or root.descendant_count > 30000:
            return {}
        items = _items(root)
        if not items or items[0].type != "package_clause":
            return {}
        if not package:
            package = _text(items[0])
        if package != _text(items[0]):
            return {}
        for node in items[1:]:
            if node.type == "type_declaration" and len(_items(node)) == 1:
                spec = _items(node)[0]
                name = _child(spec, "name")
                kind = "struct"
            elif node.type in ("method_declaration", "function_declaration"):
                name = _child(node, "name")
                kind = "function"
            else:
                continue
            _, owner = _receiver(node)
            if node.type == "method_declaration" and not owner:
                continue
            tail = owner + "::" + name if owner else name
            if tail in seen:
                return {}
            seen.add(tail)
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
    return result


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


def _constructor(decls: dict[str, _Decl], fn: _Decl, field: str) -> _Option | None:
    result = re.fullmatch(r"\(\*(\w+), error\)", _child(fn.node, "result"))
    if not result or not (obj := decls.get(result[1])) or obj.row.path != fn.row.path:
        return None
    steps = _body(fn.node)
    if not steps or steps[-1].type != "return_statement":
        return None
    params = _items(fn.node.child_by_field_name("parameters"))
    vals = _items(_items(steps[-1])[0]) if _items(steps[-1]) else []
    if len(vals) != 2 or _text(vals[-1]) != "nil":
        return None
    lit = vals[0].child_by_field_name("operand")
    if not lit or _child(lit, "type") != result[1]:
        return None
    carried = _keyed(lit)
    if not _stays_live(steps[:-1]) or any(
        re.search(r"\breturn\b(?!\s+nil\s*,(?!\s*nil\b))", _text(n)) for n in steps[:-1]
    ):
        return None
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
                found.append(_Option(typ, i, len(params), result[1], slot))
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
    recv, _ = _receiver(method)
    steps = _body(method)
    if not recv or len(re.findall(rf"\b{fn}\b", _text(method))) != 1:
        return False
    for i, step in enumerate(steps):
        if step.type != "short_var_declaration":
            continue
        values = _items(step.child_by_field_name("right"))
        if len(values) != 1 or _child(values[0], "function") != fn:
            continue
        args = _items(values[0].child_by_field_name("arguments"))
        if len(args) != target.arity or _child(args[target.position], "type") != target.name:
            return False
        literal = _keyed(args[target.position])
        siblings = set(_fields(config)) | set(_fields(bridge))
        if (
            literal.get(field) != recv + "." + field
            or not _simple(literal, field)
            or any(k != target.position and not _text(v).isidentifier() for k, v in enumerate(args))
            or not _stays_live(steps[:i])
            or _escapes(steps[:i], recv, siblings - {field})
        ):
            return False
        left = _items(step.child_by_field_name("left"))
        if len(left) != 2:
            return False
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
            return False
        return _preserves(after[1:-2], recv, out, err, _fields(decls[target.owner]))
    return False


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
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, OptionProof]:
    """Bind one inheritance edge and one call through the file that assembles the options."""
    if not _candidate(catalog) or not (parser := _parser()):
        return {}
    decls = _decls(catalog, sources, parser)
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
                    setter.row.name,
                    frozenset((host.row.name.lower(),)),
                    frozenset((prop, verb + "er")),
                    frozenset((operand, prop, verb)),
                )
                key = _key(req, digest)
                paths = host.row.path, call.caller.path, call.target.path
                proof[key] = OptionProof(paths if key not in proof else (), digest(modifier))
    return proof

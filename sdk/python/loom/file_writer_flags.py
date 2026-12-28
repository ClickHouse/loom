"""Follow a fluent Java option to the first write on a supplied stream."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from loom.file_construction import _created, _instance, _Unit
from loom.file_endpoints import (
    _BUDGET,
    _matches_span,
    _parser,
    _statements,
    _text,
    _type,
    _walk,
)
from loom.file_fallbacks import _body, _name
from loom.file_intent import sentences
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration


_OPTION = r"(?:@|(?:the|this|that) (?:option|setting|flag))"
_PREFIX = r"(?:a|the|this|that) prefix"
_OUTPUT = r"(?:the|my|our) output"
_ON = rf"(?:i|we) (?:enabled|turned on|switched on) {_OPTION}"
_SEEN = (
    rf"(?:{_OUTPUT} (?:starts|begins) with {_PREFIX}"
    rf"|(?:(?:i|we) (?:see|started seeing)|(?:i(?:'m| am)|we(?:'re| are)) seeing)"
    rf" {_PREFIX}(?: in {_OUTPUT})?)"
)
_REPORT = re.compile(
    rf"(?:{_ON},? and (?:now )?{_SEEN}|(?:after|since) {_ON}, {_SEEN}|{_SEEN} after {_ON})"
)
_ORIGIN = (
    rf"(?:{_OPTION} from (?:the|my|our) builder|(?:the|my|our) builder (?:option|setting|flag))"
)
_TRANSFER = re.compile(rf"(?:(?:trace|follow|track) {_ORIGIN} to |how does {_ORIGIN} reach )")
_VALUE = rf"(?:it|{_PREFIX})"
_SITE = r"(?:the (?:code|method|write|call) (?:that|which) )?"
_WRITE = re.compile(
    rf"(?:(?:{_SITE}(?:writes?|emits?) {_VALUE}"
    rf"|(?:(?:the (?:point|place) )?where )?{_VALUE} (?:is|gets) (?:written|emitted))"
    rf" (?:before|ahead of)|{_SITE}prepends? {_VALUE} to)"
    r" (?:the |my |our )?([a-z][a-z0-9]+)(?: output)?"
)


def request(catalog: FileCatalog, query: str) -> tuple[str, str] | None:
    """Bind one named option, a direction and the format of the output."""
    if (
        len(query) > 256
        or "prefix" not in query.lower()
        or "builder" not in query.lower()
        or "@" in query
        or _OTHER_INTENT.search(query)
    ):
        return None
    names = _ordered_anchors(query)
    if len(names) != 1 or not names[0].isidentifier() or query.count(names[0]) != 1:
        return None
    name = names[0]
    if not name.isascii() or not any(
        row.path.endswith(".java") for row in catalog._owners.get(name, ())
    ):
        return None
    parts = sentences(query.replace(name, "@"))
    if len(parts) not in (1, 2):
        return None
    for i, part in enumerate(parts):
        action = part.action.lower()
        if not (start := _TRANSFER.match(action)) or not (
            write := _WRITE.fullmatch(action[start.end() :])
        ):
            continue
        if len(parts) == 2:
            report = parts[1 - i]
            if report.asked or not _REPORT.fullmatch(report.lower):
                return None
        elif "prefix" not in action:
            return None
        return name, write[1]
    return None


def _owner(catalog: FileCatalog, path: str) -> _Declaration | None:
    row = _type(catalog, path.rsplit("/", 1)[-1][:-5])
    if not row or row.path != path or row.kind != "class":
        return None
    # Both roles require a current, explicitly declared constructor.
    return (
        row
        if any(
            d.path == path
            and d.kind == "function"
            and d.tier == "treesitter"
            and d.qualified == row.qualified + "." + row.name
            for d in catalog._owners[row.name]
        )
        else None
    )


def can_read(catalog: FileCatalog, query: str, name: str) -> bool:
    rows = catalog._owners[name]
    if (
        len(rows) != 1
        or rows[0].kind != "function"
        or rows[0].tier != "treesitter"
        or not (owner := _owner(catalog, rows[0].path))
        or rows[0].qualified != owner.qualified + "." + name
    ):
        return False
    folder = owner.path.rpartition("/")[0]
    size = next(m.size_bytes or 0 for m in catalog._modules if m.path == owner.path)
    return (
        any(
            m.path.endswith(".java")
            and m.path != owner.path
            and m.path.rpartition("/")[0] == folder
            and size + (m.size_bytes or 0) <= _BUDGET
            and (other := _owner(catalog, m.path))
            and _locations(query, (owner.path, other.path))
            for m in catalog._modules
        )
        and _parser() is not None
    )


def _unit(root: Node, owner: _Declaration, peer: str) -> _Unit | None:
    """Resolve the two types in their common package, including explicit static imports."""
    items = _statements(root)
    if (
        root.has_error
        or len(items) < 2
        or not (package := re.fullmatch(r"package ([\w.]+);", _text(items[0])))
        or not ("/" + owner.path).endswith(
            "/" + package[1].replace(".", "/") + "/" + owner.name + ".java"
        )
    ):
        return None
    imports: dict[str, str] = {}
    reserved = {owner.name, peer, "String", "Writer"}
    for item in items[1:-1]:
        match = re.fullmatch(r"import (?:static )?([\w.]+\.(\w+));", _text(item))
        if not match or match[2] in imports:
            return None
        if match[2] in reserved and _text(item) != "import java.io.Writer;":
            return None
        imports[match[2]] = match[1]
    cls = items[-1]
    reserved.update(imports)
    if (
        cls.type != "class_declaration"
        or _name(cls) != owner.name
        or not _matches_span(cls, owner)
        or not {"public", "final"} <= {n.type for n in cls.children[0].children}
        or any(cls.child_by_field_name(k) for k in ("type_parameters", "superclass", "interfaces"))
        or any(
            n.type
            in {
                "class_declaration",
                "record_declaration",
                "interface_declaration",
                "enum_declaration",
                "annotation_type_declaration",
            }
            and _name(n) in reserved
            for n in _body(cls)
        )
    ):
        return None
    return _Unit(owner, root, cls, _body(cls), set(imports.values()))


def _fields(unit: _Unit) -> dict[str, str]:
    """Index each declaration once, even for a long sequence of setters."""
    fields: dict[str, str] = {}
    for member in unit.members:
        if member.type != "field_declaration":
            continue
        declaration = _text(member)
        for var in _statements(member):
            if var.type == "variable_declarator":
                name = _name(var)
                fields[name] = "" if name in fields else declaration
    return fields


def _simple_type(node: Node) -> str:
    """A qualified spelling can still name a competing factory or writer."""
    type_node = node.child_by_field_name("type")
    if node.type == "spread_parameter":
        # The vararg type has no field label. Modifiers precede it.
        type_node = next((item for item in _statements(node) if item.type != "modifiers"), None)
    if type_node and type_node.type == "array_type":
        type_node = type_node.child_by_field_name("element")
    if type_node and type_node.type == "generic_type":
        type_node = _statements(type_node)[0]
    if type_node and type_node.type == "scoped_type_identifier":
        return _text(_statements(type_node)[-1])
    return _text(type_node)


def _bounded(unit: _Unit, *types: str) -> bool:
    return any(
        node.type == "type_bound"
        and any(name.type == "type_identifier" and _text(name) in types for name in _walk(node))
        for node in _walk(unit.root)
    )


def _one_creation(builder: _Unit, product: _Unit, target: str) -> bool:
    # A method returning a wider type can construct the same object.
    return (
        sum(
            1
            for unit in (builder, product)
            for node in _walk(unit.root)
            if node.type == "object_creation_expression" and _simple_type(node) == target
        )
        == 1
    )


def _setter(
    catalog: FileCatalog, builder: _Unit, product: _Unit, field: str, fields: Mapping[str, str]
) -> str:
    # Without an explicit no-argument constructor a vararg constructor
    # can enable the option even on a default builder.
    constructors = builder.declarations(catalog, builder.owner.name)
    defaults = [
        ctor for ctor in constructors if not _statements(ctor.child_by_field_name("parameters"))
    ]
    if (
        len(defaults) != 1
        or _body(defaults[0])
        or not any(n.type == "public" for n in defaults[0].children[0].children)
        or _bounded(builder, builder.owner.name)
        or any(
            m.type == "method_declaration" and _simple_type(m) == product.owner.name
            for m in product.members
        )
        or any(m.type in ("block", "static_initializer") for m in builder.members)
    ):
        return ""
    initial = re.fullmatch(rf"boolean {field}(?: = (\w+))?;", fields.get(field, ""))
    if not initial or (
        initial[1] not in (None, "false")
        and not re.fullmatch(
            rf"(?:private )?static final boolean {initial[1]} = false;", fields.get(initial[1], "")
        )
    ):
        return ""
    factories, setters = [], []
    for method in builder.members:
        if method.type != "method_declaration":
            continue
        result = _text(method.child_by_field_name("type"))
        if _simple_type(method) == product.owner.name or _created(method, result) == ["this"]:
            factories.append(method)
        if (
            result == builder.owner.name
            and len(steps := _body(method)) == 2
            and _text(steps[0]) == f"this.{field} = true;"
            and _text(steps[1]) == "return this;"
        ):
            setters.append(method)
    if (
        len(factories) != 1
        or len(setters) != 1
        or not _one_creation(builder, product, product.owner.name)
        or _created(factories[0], product.owner.name) != ["this"]
    ):
        return ""
    for method, result in ((factories[0], product.owner.name), (setters[0], builder.owner.name)):
        if (
            not _instance(method, result)
            or _statements(method.child_by_field_name("parameters"))
            or builder.method(catalog, _name(method)) != method
        ):
            return ""
    name = _name(setters[0])
    return name if len(catalog._owners.get(name, ())) == 1 else ""


def _map_copy(
    builder: _Unit, product: _Unit, arg: str, step: str, fields: Mapping[str, str]
) -> bool:
    # An arbitrary constructor can change the flag through an alias of the
    # builder. Only recognize a copy of a final map initialized in place.
    match = re.fullmatch(rf"this\.\w+ = new HashMap<>\({arg}\.(\w+)\);", step)
    return bool(
        match
        and "java.util.HashMap" in product.imports
        and "java.util.HashMap" in builder.imports
        and re.fullmatch(
            r"final (?:HashMap|Map)<[\w ?,<>.]+> \w+ = new HashMap<>\(\);",
            fields.get(match[1], ""),
        )
    )


def _copied(
    catalog: FileCatalog,
    product: _Unit,
    builder: _Unit,
    field: str,
    builder_fields: Mapping[str, str],
    product_fields: Mapping[str, str],
) -> str:
    # Initializer blocks can run before the first constructor statement.
    if any(node.type in ("block", "static_initializer") for node in product.members):
        return ""
    if not re.fullmatch(rf"(?:private )?final boolean {field};", product_fields.get(field, "")):
        return ""
    ctors = product.declarations(catalog, product.owner.name)
    choices = [c for c in ctors if _statements(c.child_by_field_name("parameters"))]
    if len(choices) != 1 or len(ctors) > 2:
        return ""
    ctor = choices[0]
    arg = re.fullmatch(
        rf"\({builder.owner.name} (\w+)\)", _text(ctor.child_by_field_name("parameters"))
    )
    if (
        not arg
        or ctor.child_by_field_name("type_parameters")
        or any(n.type == "private" for n in ctor.children[0].children)
    ):
        return ""
    # A syntax tree can still represent two assignments to a final field.
    if (
        sum(
            1
            for node in _walk(ctor)
            if node.type == "assignment_expression"
            and (left := node.child_by_field_name("left"))
            and (_text(left.child_by_field_name("field")) == field or _text(left) == field)
        )
        != 1
    ):
        return ""
    # Before the copy, accept only other field copies. Passing the builder
    # itself to a call could change the option before it is read.
    for step in _body(ctor):
        if value := re.fullmatch(rf"this\.{field} = {arg[1]}\.(\w+);", _text(step)):
            return value[1]
        if not re.fullmatch(rf"this\.\w+ = {arg[1]}\.\w+;", _text(step)) and not _map_copy(
            builder, product, arg[1], _text(step), builder_fields
        ):
            break
    return ""


def _writer(
    catalog: FileCatalog, builder: _Unit, product: _Unit, fields: Mapping[str, str]
) -> tuple[str, str] | None:
    if "java.io.Writer" not in product.imports:
        return None
    writers = [
        m
        for unit in (builder, product)
        for m in unit.members
        if m.type == "method_declaration"
        and any(
            _simple_type(p) == "Writer" for p in _statements(m.child_by_field_name("parameters"))
        )
    ]
    if len(writers) != 1 or writers[0] not in product.members:
        return None
    method = writers[0]
    result = _text(method.child_by_field_name("type"))
    arg = re.fullmatch(r"\(Writer (\w+)\)", _text(method.child_by_field_name("parameters")))
    steps = _body(method)
    if (
        not arg
        or not re.fullmatch(r"[A-Z]\w+Writer", result)
        or any(
            n != method and (_name(n) == result or _simple_type(n) == result)
            for unit in (builder, product)
            for n in unit.members
        )
        or any(_bounded(unit, "Writer", result, product.owner.name) for unit in (builder, product))
        or not _one_creation(builder, product, result)
        or not _instance(method, result)
        or product.method(catalog, _name(method)) != method
        or len(steps) < 3
        or steps[0].type != "if_statement"
        or steps[0].child_by_field_name("alternative")
    ):
        return None
    stream = arg[1]
    guard = re.fullmatch(r"\((?:this\.)?(\w+)\)", _text(steps[0].child_by_field_name("condition")))
    writes = _statements(steps[0].child_by_field_name("consequence"))
    if not guard or len(writes) != 1:
        return None
    write = re.fullmatch(rf"{stream}\.write\((\w+)\);", _text(writes[0]))
    wrap = re.fullmatch(rf"{result} (\w+) = new {result}\({stream}\);", _text(steps[1]))
    if (
        not write
        or not wrap
        or len({guard[1], stream, write[1], wrap[1]}) != 4
        or not re.fullmatch(
            rf'private static final String {write[1]} = "(?:[^"\\\n]|\\.)+";',
            fields.get(write[1], ""),
        )
        or _text(steps[-1]) != f"return {wrap[1]};"
    ):
        return None
    # Only the field declaration and the guarded write may name the prefix.
    if sum(n.type == "identifier" and _text(n) == write[1] for n in _walk(product.root)) != 2:
        return None
    for step in steps[2:-1]:
        # Allow simple option setters but no further output operations.
        setting = re.fullmatch(
            rf"{wrap[1]}\.set[A-Z]\w*\((\w+)(?: == null \? \w+\.\w+ : \1)?\);",
            _text(step),
        )
        if not setting or setting[1] in (wrap[1], stream) or not fields.get(setting[1]):
            return None
    return guard[1], result.removesuffix("Writer").lower()


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, tuple[str, ...]]:
    """Parse only direct factory pairs with a possible stream write."""
    targets = {
        row.name: row
        for path, text in sources.items()
        if "java.io.Writer;" in text
        and ".write(" in text
        and "final boolean " in text
        and (row := _owner(catalog, path))
    }
    if not targets:
        return {}
    pairs = [
        (owner, targets[name])
        for path, text in sources.items()
        if "return this;" in text and " = true;" in text and (owner := _owner(catalog, path))
        for name in set(re.findall(r"\breturn new (\w+)\(this\);", text))
        if name in targets
        and targets[name].path != path
        and targets[name].path.rpartition("/")[0] == path.rpartition("/")[0]
    ]
    paths = {row.path for pair in pairs for row in pair}
    if (
        not pairs
        or len(pairs) > 4
        or any(
            "\\u" in sources[path] or "\r" in sources[path].replace("\r\n", "") for path in paths
        )
        or sum(len(sources[path].encode()) for path in paths) > _BUDGET
        or not (parser := _parser())
    ):
        return {}
    roots = {path: parser.parse(sources[path].encode()).root_node for path in paths}
    found: dict[bytes, tuple[str, ...]] = {}
    for owner, target in pairs:
        if (
            (product := _unit(roots[target.path], target, owner.name))
            and (builder := _unit(roots[owner.path], owner, target.name))
            and _text(_statements(product.root)[0]) == _text(_statements(builder.root)[0])
            and (builder_fields := _fields(builder))
            and (product_fields := _fields(product))
            and (writer := _writer(catalog, builder, product, product_fields))
            and (
                field := _copied(
                    catalog, product, builder, writer[0], builder_fields, product_fields
                )
            )
            and (option := _setter(catalog, builder, product, field, builder_fields))
        ):
            key = digest(option + ":" + writer[1])
            found[key] = (owner.path, target.path)
    return found

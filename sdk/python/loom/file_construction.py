"""Follow a returned Java object to its constructor and a checked argument."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom.file_endpoints import (
    _BUDGET,
    _MAX_FILE,
    _imports,
    _matches_span,
    _parser,
    _statements,
    _text,
    _type,
    _walk,
)
from loom.file_fallbacks import _body, _name
from loom.file_intent import location_request, paired_locations, sentences
from loom.file_selection import _OTHER_INTENT, _locations, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration


_JAVA_LANG = {"String", "Number", "IllegalArgumentException", "NullPointerException"}
_VIEW = re.compile(
    r"(adding|inserting|setting) (?:a )?(?:Java )?null at index (?:\d+|zero|one|two) "
    r"(?:through|to|in) (?:the )?list view of (?:an? |the )?([a-z]+(?: [a-z]+){0,2}) "
    r"(?:throws|fails)",
    re.I,
)
_GUARD = re.compile(
    r"where is (?:the )?(?:list )?view (?:created|built|constructed|returned),? and "
    r"where does (?:it|the view) (?:reject|refuse|check) (?:the )?([a-z]+) before "
    r"(?:updating|changing|modifying) (?:the )?(?:backing|underlying|wrapped) list",
    re.I,
)
_SUPPLY = re.compile(
    r"(?:[Ww]hen )?(?:I|we) (?:give|pass|send|supply) ([a-z]+(?: [a-z]+)?) to "
    r"([a-z]\w*)(?: for ([a-z]+ [a-z]+))?"
)
_ALLOW = re.compile(
    r"[Ww]here is (?:the )?(?:string|input|value|argument) (?:checked|validated) to "
    r"(?:allow|permit|accept) only ([a-z]+(?: [a-z]+)?) and ([a-z]+(?: [a-z]+)?)"
)
_CHARACTERS = {
    "tab": r"\t",
    "space": " ",
    "line feed": r"\n",
    "newline": r"\n",
    "carriage return": r"\r",
    "comma": ",",
    "dot": ".",
    "period": ".",
    "slash": "/",
    "semicolon": ";",
    "colon": ":",
    "underscore": "_",
}


def _character(word: str) -> str:
    name = word.removesuffix("es") if word.endswith("shes") else word.removesuffix("s")
    return _CHARACTERS.get(name, "")


_ACCESSOR = r"([A-Za-z_]\w*)\.([A-Za-z_]\w*)\(\)"
_WRITE = r"(add|set)\((0|[1-9]\d{0,9}), *null\)"
_RESULT = r" (?:throws|fails)"
_CHAIN = re.compile(r"(?:Calling )?" + _ACCESSOR + r"\." + _WRITE + _RESULT)
_RECEIVER = re.compile(
    r"(?:Calling )?"
    + _WRITE
    + r" (?:on|through) (?:the )?(?:list|view)(?: (?:I|we) got)? from "
    + _ACCESSOR
    + _RESULT
)
_CREATION = re.compile(
    r"where (?:is )?(?:the )?(?:live |backed )?list view "
    r"(?:is )?(?:created|built|constructed|returned)"
)
_REJECTION = re.compile(
    r"where (?:does )?indexed (insertion|replacement) (?:rejects?|refuses?) (?:java )?null"
)


def _view_call(catalog: FileCatalog, query: str) -> str:
    """Match the named getter and the checked argument of the indexed overload."""
    if not (pair := paired_locations(query)) or not _CREATION.fullmatch(pair.first.lower()):
        return ""
    if not (effect := _REJECTION.fullmatch(pair.second.lower())):
        return ""
    if chain := _CHAIN.fullmatch(pair.report):
        owner, getter, op, index = chain.groups()
    elif call := _RECEIVER.fullmatch(pair.report):
        op, index, owner, getter = call.groups()
    else:
        return ""
    if int(index) > 2**31 - 1 or op != ("add" if effect[1] == "insertion" else "set"):
        return ""
    name = f"{owner}.{getter}"
    rows = catalog._matches(name)
    if (
        len(rows) != 1
        or not (cls := _type(catalog, owner))
        or rows[0].path != cls.path
        or rows[0].qualified != f"{cls.qualified}.{getter}"
        or rows[0].kind != "function"
        or rows[0].tier != "treesitter"
    ):
        return ""
    return f"{name}().{op}(int,null)"


def _request(catalog: FileCatalog, query: str) -> tuple[str, str, int] | None:
    if len(query) > 256 or _OTHER_INTENT.search(query):
        return None
    if "list view" in query.lower():
        if key := _view_call(catalog, query):
            return key, "", 2
        parts = sentences(query)
        if len(parts) != 2 or parts[0].asked or not (event := _VIEW.fullmatch(parts[0].text)):
            return None
        if not (guard := _GUARD.fullmatch(parts[1].action)):
            return None
        owner = event[2].replace(" ", "").lower()
        names = [n for n in catalog._owners if n.lower() == owner]
        if (
            len(names) == 1
            and _type(catalog, names[0])
            and _spelling(names[0], all_words=True) == _spelling(event[2], all_words=True)
        ):
            op = "set" if event[1].lower() == "setting" else "add"
            return f"{names[0]}.{op}:{guard[1]}", "", 2
    elif " only " in query and (ask := location_request(query)):
        report, check = _SUPPLY.fullmatch(ask.report), _ALLOW.fullmatch(ask.action)
        if not report or not check:
            return None
        rejected = _character(report[1])
        allowed = {_character(check[1]), _character(check[2])}
        rows = catalog._owners.get(report[2], ())
        if (
            rejected
            and rejected not in allowed
            and len(allowed) == 2
            and "" not in allowed
            and len(rows) == 1
            and rows[0].path.endswith(".java")
            and rows[0].kind == "function"
            and rows[0].tier == "treesitter"
        ):
            return report[2] + ":" + "".join(sorted(allowed)), report[3] or "", 1
    return None


def can_construct(catalog: FileCatalog, query: str, paths: tuple[str, ...]) -> bool:
    return bool(
        (ask := _request(catalog, query))
        and len(paths) >= ask[2]
        and _locations(query, paths[: ask[2]])
        and _parser() is not None
    )


class Construction(NamedTuple):
    paths: tuple[str, ...]
    contexts: frozenset[bytes] = frozenset()


def construction_paths(
    catalog: FileCatalog,
    query: str,
    sites: Mapping[bytes, Construction | None],
    digest: Callable[[str], bytes],
) -> tuple[str, ...]:
    if (
        not sites
        or not (ask := _request(catalog, query))
        or not (site := sites.get(digest(ask[0])))
    ):
        return ()
    if ask[1] and digest(ask[1]) not in site.contexts:
        return ()
    return _locations(query, site.paths)


class _Unit(NamedTuple):
    owner: _Declaration
    root: Node
    cls: Node
    members: list[Node]
    imports: set[str]

    def declarations(self, catalog: FileCatalog, name: str) -> list[Node]:
        kind = "constructor_declaration" if name == self.owner.name else "method_declaration"
        methods = [n for n in self.members if n.type == kind and _name(n) == name]
        rows = [
            d
            for d in catalog._owners.get(name, ())
            if d.path == self.owner.path and d.qualified == self.owner.qualified + "." + name
        ]
        rows.sort(key=lambda row: row.start)
        if len(methods) != len(rows) or not all(
            row.tier == "treesitter" and row.kind == "function" and _matches_span(node, row)
            for node, row in zip(methods, rows, strict=True)
        ):
            return []
        return methods

    def method(self, catalog: FileCatalog, name: str) -> Node | None:
        methods = self.declarations(catalog, name)
        return methods[0] if len(methods) == 1 else None


def _unit(root: Node, owner: _Declaration) -> _Unit | None:
    types = [
        n for n in _statements(root) if n.type not in ("package_declaration", "import_declaration")
    ]
    if root.has_error or len(types) != 1 or types[0].type != "class_declaration":
        return None
    cls = types[0]
    modifiers = {n.type for n in cls.children[0].children}
    if (
        owner.kind != "class"
        or not _matches_span(cls, owner)
        or _name(cls) != owner.name
        or "public" not in modifiers
        or "abstract" in modifiers
    ):
        return None
    packages = [n for n in root.named_children if n.type == "package_declaration"]
    if (
        len(packages) != 1
        or not (package := re.fullmatch(r"package ([\w.]+);", _text(packages[0])))
        or not ("/" + owner.path).endswith(
            "/" + package[1].replace(".", "/") + "/" + owner.name + ".java"
        )
    ):
        return None
    implicit = _JAVA_LANG | {owner.name}
    imports = {}
    for n in root.named_children:
        if n.type == "import_declaration":
            m = re.fullmatch(r"import ([\w.]+\.(\w+));", _text(n))
            if not m or m[2] in imports or m[2] in implicit:
                return None
            imports[m[2]] = m[1]
    names = implicit | imports.keys()
    if any(
        _name(n) in {"Objects", "String"}
        or (n.type == "class_declaration" and n != cls)
        or (n.type == "type_parameter" and _text(n).split()[0] in names)
        for n in _walk(cls)
    ):
        return None
    return _Unit(owner, root, cls, _body(cls), set(imports.values()))


def _instance(method: Node, result: str) -> bool:
    modifiers = {n.type for n in method.children[0].children}
    return (
        "public" in modifiers
        and "static" not in modifiers
        and not method.child_by_field_name("type_parameters")
        and _text(method.child_by_field_name("type")) == result
    )


def _created(method: Node, target: str) -> list[str]:
    """Only a direct return can identify the concrete instance and argument positions."""
    body = _body(method)
    if len(body) != 1 or body[0].type != "return_statement":
        return []
    expressions = _statements(body[0])
    if len(expressions) != 1 or expressions[0].type != "object_creation_expression":
        return []
    call = expressions[0]
    if (
        _text(call.child_by_field_name("type")) not in (target, target + "<>")
        or len(_statements(call)) != 2
    ):
        return []
    return [_text(n) for n in _statements(call.child_by_field_name("arguments"))]


def _throws(guard: Node, exception: str) -> str:
    failure = _statements(guard.child_by_field_name("consequence"))
    if (
        guard.type != "if_statement"
        or guard.child_by_field_name("alternative")
        or len(failure) != 1
        or not re.fullmatch(rf'throw new {exception}\(\s*(?:"[^"]*")?\s*\);', _text(failure[0]))
    ):
        return ""
    return _text(guard.child_by_field_name("condition"))


def _guarded(catalog: FileCatalog, unit: _Unit, op: str, field: str, generic: str) -> str:
    method = unit.method(catalog, op)
    if (
        not method
        or not _instance(method, "void" if op == "add" else generic)
        or len(steps := _body(method)) != 1
    ):
        return ""
    arg = re.fullmatch(
        rf"\(int (\w+), {generic} (\w+)\)", _text(method.child_by_field_name("parameters"))
    )
    if not arg or field in arg.groups():
        return ""
    prefix = "" if op == "add" else "return "
    if "java.util.Objects" in unit.imports and _text(steps[0]) == (
        f"{prefix}{field}.{op}({arg[1]}, Objects.requireNonNull({arg[2]}));"
    ):
        return arg[2]
    call = re.fullmatch(rf"{prefix}{field}\.{op}\({arg[1]}, (\w+)\({arg[2]}\)\);", _text(steps[0]))
    if not call or not (check := unit.method(catalog, call[1])):
        return ""
    parameter = re.fullmatch(
        rf"private {generic} \w+\({generic} (\w+)\)\s*", _text(check).partition("{")[0]
    )
    body = _body(check)
    if (
        parameter
        and len(body) == 2
        and _throws(body[0], "NullPointerException") == f"({parameter[1]} == null)"
        and _text(body[1]) == f"return {parameter[1]};"
    ):
        return arg[2]
    return ""


def _backed(catalog: FileCatalog, caller: _Unit, item: str, field: str) -> bool:
    declaration = f"private final ArrayList<{item}> {field}"
    if any(_text(n) == declaration + " = new ArrayList<>();" for n in caller.members):
        return True
    if not any(_text(n) == declaration + ";" for n in caller.members):
        return False
    constructors = caller.declarations(catalog, caller.owner.name)
    for n in constructors:
        param = re.fullmatch(r"\((?:int (\w+))?\)", _text(n.child_by_field_name("parameters")))
        if not param or param[1] == field or len(steps := _body(n)) != 1:
            return False
        if _text(steps[0]).removeprefix("this.") != f"{field} = new ArrayList<>({param[1] or ''});":
            return False
    return bool(constructors)


def _distinct(caller: _Unit, method: Node, item: str, field: str) -> bool:
    """An unknown reference can expose a cached view without naming its backing field."""
    result = method.child_by_field_name("type")
    if not result:
        return False
    if result.type in {"void_type", "boolean_type", "integral_type", "floating_point_type"}:
        return True
    name = _text(result)
    if name in {"Number", "String"} or (
        name in {"BigInteger", "BigDecimal"} and f"java.math.{name}" in caller.imports
    ):
        return True
    if name == caller.owner.name:
        return any(n.type == "final" for n in caller.cls.children[0].children)
    if name == f"Iterator<{item}>" and "java.util.Iterator" in caller.imports:
        return [_text(n) for n in _body(method)] == [f"return {field}.iterator();"]
    if name != item:
        return False
    returns = [_text(n) for n in _walk(method) if n.type == "return_statement"]
    return bool(returns) and all(re.fullmatch(rf"return {field}\.get\(\d+\);", r) for r in returns)


def _view(
    catalog: FileCatalog, caller: _Unit, unit: _Unit, constructor: Node
) -> Iterator[tuple[str, Construction]]:
    getters = [
        n
        for n in caller.members
        if n.type == "method_declaration" and not _statements(n.child_by_field_name("parameters"))
    ]
    direct = [n for n in getters if _text(n.child_by_field_name("type")).startswith("List<")]
    if (
        len(direct) != 1
        or caller.method(catalog, _name(direct[0])) != direct[0]
        or not _instance(constructor, "")
        or not {"java.util.ArrayList", "java.util.List"} <= caller.imports
        or not {"java.util.AbstractList", "java.util.ArrayList"} <= unit.imports
    ):
        return
    method = direct[0]
    args = _created(method, unit.owner.name)
    item = re.fullmatch(r"List<(\w+)>", _text(method.child_by_field_name("type")))
    if (
        len(args) != 1
        or not args[0].isidentifier()
        or not item
        or not _instance(method, item[0])
        or not _backed(catalog, caller, item[1], args[0])
        or not all(_distinct(caller, n, item[1], args[0]) for n in getters if n != method)
    ):
        return
    base = re.fullmatch(
        r"extends AbstractList<(\w+)>",
        _text(unit.cls.child_by_field_name("superclass")),
    )
    if not base or _text(unit.cls.child_by_field_name("type_parameters")) != f"<{base[1]}>":
        return
    generic = base[1]
    param = re.fullmatch(
        rf"\(ArrayList<{generic}> (\w+)\)", _text(constructor.child_by_field_name("parameters"))
    )
    steps = _body(constructor)
    if not param or len(steps) != 1:
        return
    store = re.fullmatch(r"this\.(\w+) = (.+);", _text(steps[0]))
    if not store or not any(
        _text(n) == f"private final ArrayList<{generic}> {store[1]};" for n in unit.members
    ):
        return
    if store[2] != param[1] and (
        "java.util.Objects" not in unit.imports or store[2] != f"Objects.requireNonNull({param[1]})"
    ):
        return
    for op in ("add", "set"):
        if checked := _guarded(catalog, unit, op, store[1], generic):
            site = Construction((caller.owner.path, unit.owner.path))
            yield f"{caller.owner.name}.{op}:{checked}", site
            yield f"{caller.owner.name}.{_name(method)}().{op}(int,null)", site


_MATCH = re.compile(r'\(!(\w+)\.matches\("\[((?:\\[rnt]|[ .,;:/_]){1,12})\][*+]"\)\)')


def _strings(
    catalog: FileCatalog, unit: _Unit, constructor: Node, digest: Callable[[str], bytes]
) -> Iterator[tuple[str, Construction]]:
    params = _statements(constructor.child_by_field_name("parameters"))
    names = [_name(n) for n in params]
    guards = {}
    stored = set()
    for step in _body(constructor):
        if check := _MATCH.fullmatch(_throws(step, "IllegalArgumentException")):
            if check[1] in guards or check[1] in stored:
                return
            guards[check[1]] = "".join(sorted(set(re.findall(r"\\[rnt]|.", check[2]))))
        elif save := re.fullmatch(r"this\.(\w+) = \1;", _text(step)):
            stored.add(save[1])
        elif "java.util.Objects" not in unit.imports or not re.fullmatch(
            r'Objects\.requireNonNull\(\w+(?:, "[^"]*")?\);', _text(step)
        ):
            return
    if not guards or set(names) != stored:
        return
    # Tie contextual wording to a documented, named preset of the same type.
    owner = unit.owner.name
    preset = re.compile(rf"public static final {owner} (\w+) = new {owner}\(")
    contexts = frozenset(
        digest(a + " " + b)
        for n in unit.members
        if n.type == "field_declaration"
        and (label := preset.match(_text(n)))
        and (doc := n.prev_named_sibling)
        and doc.type == "block_comment"
        and (summary := _text(doc).partition(".")[0].lower()).startswith("/**")
        and not re.search(r"\b(?:not|never|without|except)\b", summary)
        for a, b in pairwise(re.findall("[a-z]+", summary))
        if a in label[1].lower().split("_")
    )
    for method in unit.members:
        if method.type != "method_declaration" or not _instance(method, unit.owner.name):
            continue
        arg = re.fullmatch(r"\(String (\w+)\)", _text(method.child_by_field_name("parameters")))
        args = _created(method, unit.owner.name)
        if not arg or len(args) != len(names) or args.count(arg[1]) != 1:
            continue
        index = args.index(arg[1])
        name = names[index]
        if (
            name in guards
            and unit.method(catalog, _name(method)) == method
            and any(_text(n) == f"private final String {name};" for n in unit.members)
            and _text(params[index]) == f"String {name}"
            and all(a == arg[1] or a == "this." + b for a, b in zip(args, names, strict=True))
        ):
            yield _name(method) + ":" + guards[name], Construction((unit.owner.path,), contexts)


def construction_sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, Construction | None]:
    standard = _JAVA_LANG | {"Objects", "List", "AbstractList", "ArrayList"}
    if not standard.isdisjoint(catalog._owners):
        return {}
    targets = {
        row.name: row
        for path, text in sources.items()
        if ("AbstractList<" in text or '.matches("[' in text)
        and (row := _type(catalog, path.rsplit("/", 1)[-1][:-5]))
        and row.path == path
    }
    if not targets:
        return {}
    routes = {
        (p, targets[name].path)
        for p, text in sources.items()
        for name in re.findall(r"\breturn\s+new\s+(\w+)", text)
        if name in targets
    }
    paths = {p for r in routes for p in r}
    sizes = [len(sources[p].encode()) for p in paths]
    if (
        not paths
        or len(paths) > 16
        or max(sizes) > _MAX_FILE
        or sum(sizes) > _BUDGET
        or not (parser := _parser())
    ):
        return {}
    units = {
        p: u
        for p in paths
        if "\\u" not in sources[p]
        and (row := _type(catalog, p.rsplit("/", 1)[-1][:-5]))
        and row.path == p
        and (u := _unit(parser.parse(sources[p].encode()).root_node, row))
    }
    sites: dict[bytes, Construction | None] = {}
    for source, path in sorted(routes):
        caller, unit = units.get(source), units.get(path)
        if not caller or not unit or not (constructor := unit.method(catalog, unit.owner.name)):
            continue
        if source == path:
            facts = _strings(catalog, unit, constructor, digest)
        elif unit.owner.name in _imports(caller.root, caller.owner, catalog, sources):
            facts = _view(catalog, caller, unit, constructor)
        else:
            continue
        for key, site in facts:
            marker = digest(key)
            sites[marker] = None if marker in sites else site
    return sites

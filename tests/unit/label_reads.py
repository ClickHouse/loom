"""Which functions of the server read a labelled table (a head, a dependent, a labelled
history, or a derived table that carries removals), and which take the read's namespace
condition from `label_scope`.

A function reads a table when one of its strings names it after `FROM` or `JOIN`, directly
(`loom.documents`), through a constant assigned the name (`TABLE = "loom.documents"`, this
module's or one it imports), or through a module-level string it uses that does, or a
module-level tuple, list or dict of such strings' names (`STATEMENTS = (_ONE, _TWO)`, a
dict by its values). A module-level string built by a `replace` of a string literal, on a
module string assigned before, a literal or an f-string (`ONE = _ALL.replace("<of>", "")`),
alone, in a concatenation or as an element of a tuple, list or dict, is that text with the
module strings it and the replacement are built of (a name, a side of `+`, an f-string's
field that is a name) written out and the replacement made across all of it, as Python
makes it, and reads what that text reads, and what each name it could not write out
(`{X.strip()}`) reads. One built any other way (`_ALL.format(p="")`,
`textwrap.dedent(_ALL)`, `_sql(_ALL)`, `_ALL.replace(...).strip()`, a `replace` in an
f-string's field, or in a tuple, dict or `+` beside a call) reads what each name its value
uses reads, but a dict's keys, which a lookup does not read. A name assigned a value built
of itself (`_ALL = _ALL.strip()`) reads what it read before. A call adds the strings and
names handed to it, never the statement the called function builds
(`_EVIDENCE = _recorded(...)`), which the census judges by that function's own reads.
Whether a constant names a table (`TABLE = "loom.documents"`) is read from its own text,
before the names its value uses; one assigned a value with no text of its own built of
itself (`TABLE = _qualified(TABLE)`) keeps the table it named. A string imported from
another module counts for the tables it names itself, never for those of the names it
holds, so an imported tuple of statement names reads nothing. A module-level constant
built of calls that each name a table (`table="loom.documents"`) reads each one, as the
statements its functions build from it do. A function reads a field of a parameter
annotated with a bare class name of its module (`copy: Copy`, `copy.dead_keys`), its own
or that of a function it is nested in, as the strings each module-level instance
(`FACTS = Copy(dead_keys=...)`) gives that field by keyword; a field given by a name or by
position, or a parameter annotated otherwise (`Copy | None`, `mod.Copy`, `"Copy"`), is
not followed. A function also reads the tables of each statement builder it calls (a
function `analyse` is told builds a statement around the condition its caller hands it),
so a caller that hands a builder the plain namespace term is a read without the
condition. A function is guarded when it calls a `label_scope`
condition (`where`, `where_stored`, `where_pg`, `terms`, `fill`, `filled`,
`namespaces_sql`, `pg_namespaces`, `pg_namespaces_with_key`, `admits`, `admits_row`,
`kept_rows`), asks for a labelled org scope (`resolve_org_scope` or
`every_namespace_scope` with `labelled=True`), calls a guarded function that reads no
labelled table itself (a condition builder, in its module or imported), or is nested in a
guarded function. A `fill` or `filled` whose statements, as far as the function's own
strings and the module strings they name show them, hold the `/*key*/` place and no
`/*label*/` or `/*newest_label*/` one renders the names alone, as `key_sql` does, and
guards nothing. A function that applies `admits` to rows it is handed (`ROW_FILTERS`)
builds no condition: a call to it guards no read of its caller. A function that takes the
plain filter (`label_scope.every_row`), or builds a `LabelScope` by hand, is marked too.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from server.core import label_scope

# The history tables carry the label columns of the versions they hold, and
# `loom.memory_current` holds the Postgres heads of `loom.memory` when Postgres holds live
# memory, so a read of either serves the same rows.
TABLES = frozenset(
    t.removeprefix("loom.")
    for t in label_scope.LABELLED_TABLES
    | label_scope.DEPENDENT_TABLES
    | label_scope.LABELLED_HISTORY.keys()
    | label_scope.CARRYING_DERIVED
) | {"memory_current"}
_FROM = re.compile(r"\b(?:FROM|JOIN)\s+loom\.(\w+)\b", re.IGNORECASE)
_FROM_NAME = re.compile(r"\b(?:FROM|JOIN)\s+\{(\w+)\}", re.IGNORECASE)
_NAMED = re.compile(r"^loom\.(\w+)$")
_FIELD = re.compile(r"\{(\w+)\}")
# A namespace term of the read's own, beside the helper's condition.
OWN_TERM = re.compile(r"\bnamespace\s*(?:=|IN)\s*\{", re.IGNORECASE)
# The table a `FROM` or `JOIN` reads, when it names one or a constant that does (not a
# subquery). An `ARRAY JOIN` unrolls a column of the rows already read and reads no table.
_SOURCE = re.compile(r"\b(?:FROM|(?<!ARRAY\s)JOIN)\s+(?:loom\.(\w+)|\{(\w+)\})?", re.IGNORECASE)
_SELECT = re.compile(r"\bSELECT\b", re.IGNORECASE)
# The calls that apply the condition; not `key_sql`, which filters by the names alone, nor
# `scope`, which only computes the condition. A `fill` or `filled` applies it when its
# statement holds a place of the whole condition (`_FILLS`).
_FILLS = frozenset({"fill", "filled"})
_CONDITIONS = _FILLS | frozenset(
    {
        "where",
        "where_stored",
        "where_pg",
        "terms",
        "namespaces_sql",
        "pg_namespaces",
        "pg_namespaces_with_key",
        "admits",
        "admits_row",
        "kept_rows",
    }
)
_ORG_SCOPES = frozenset({"resolve_org_scope", "every_namespace_scope"})
# (module, function) of each function that tests rows it is handed with `admits`: the
# summary verifier's test of a digest's sources. A worker that calls the verifier reads
# its own rows with no condition, which its exemption names.
ROW_FILTERS = frozenset({("server.memory.store.summary_sources", "_usable")})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class Function:
    module: str
    name: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    parent: Function | None
    method: bool  # defined in a class body: no plain or module call names it
    texts: list[str] = field(default_factory=list)
    names: set[str] = field(default_factory=set)  # module-level names it loads
    typed: dict[str, str] = field(default_factory=dict)  # parameter -> its annotated class
    calls: set[tuple[str, str]] = field(default_factory=set)  # (module or "", function)
    direct: bool = False  # calls a label_scope condition or a labelled org scope
    fills: bool = False  # calls `fill` or `filled`, which `analyse` judges by their places
    own_term: bool = False  # calls not_reserved_sql
    plain: bool = False  # takes the plain filter (`label_scope.every_row`)
    builds_scope: bool = False  # builds a `LabelScope` by hand
    tables: set[str] = field(default_factory=set)
    guarded: bool = False

    @property
    def key(self) -> str:
        return f"{self.module}:{self.name}"


@dataclass
class Module:
    name: str
    path: str
    tree: ast.Module
    constants: dict[str, str] = field(default_factory=dict)  # name -> its text
    # a constant whose own text, before the names its value uses, is a table's name -> it
    table_names: dict[str, str] = field(default_factory=dict)
    # (class, field) -> the text each module-level instance of the class gives the field
    fields: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)  # alias -> (module, name)
    # a name of the module's (its own or imported) -> the table it names, once analysed
    named: dict[str, str] = field(default_factory=dict)
    modules: dict[str, str] = field(default_factory=dict)  # alias -> module
    functions: list[Function] = field(default_factory=list)


def module_name(path: Path, root: Path) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts)


def _text(node: ast.AST, constants: Mapping[str, str] | None = None) -> str | None:
    """A string, an f-string or a concatenation as one text; given the texts the module
    assigned so far (`constants`), a `replace` too (`_replaced`)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            "{" + ast.unparse(part.value) + "}"
            if isinstance(part, ast.FormattedValue)
            else str(getattr(part, "value", ""))
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _part(node.left, constants), _part(node.right, constants)
        return None if left is None or right is None else left + right
    return None if constants is None else _replaced(node, constants)


def _part(node: ast.AST, constants: Mapping[str, str] | None = None) -> str | None:
    """`_text` of one side of a concatenation, a name standing for what it names."""
    return "{" + node.id + "}" if isinstance(node, ast.Name) else _text(node, constants)


def _replaced(node: ast.AST, constants: Mapping[str, str]) -> str | None:
    """`X.replace(old, new)` of a string `old`, on a text or on a name of `constants`, as
    that text with its fields of `constants` expanded (`_expanded`) and `old` replaced by
    the text of `new`, its fields expanded too, across all of it, as Python replaces it
    in the whole string; None for any other node. A field `old` spells (`{T}`) is left
    for the replacement, even where a module string shares its name."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
        and len(node.args) == 2
        and not node.keywords
    ):
        return None
    receiver, (old, new) = node.func.value, node.args
    if not (isinstance(old, ast.Constant) and isinstance(old.value, str)):
        return None
    if isinstance(receiver, ast.Name):
        held = constants.get(receiver.id)
    else:
        held = _text(receiver, constants)
    given = _part(new, constants)
    if held is None or given is None:
        return None
    literal = frozenset(_FIELD.findall(old.value))
    return _expanded(held, constants, literal).replace(old.value, _expanded(given, constants))


def _expanded(text: str, constants: Mapping[str, str], seen: frozenset[str] = frozenset()) -> str:
    """`text` with each `{name}` field of a name of `constants` replaced by that name's
    text, expanded in turn."""

    def expand(field: re.Match[str]) -> str:
        name = field[1]
        if name in seen or name not in constants:
            return field[0]
        return _expanded(constants[name], constants, seen | {name})

    return _FIELD.sub(expand, text)


def _with_names(text: str | None, used: Iterable[str]) -> str | None:
    """`text`, the text of a module-level value, with the `{name}` field of each name the
    value uses (`_names`) that `text` does not hold as one, so a value built of a module
    string by a call or a method (`_sql(X)`, `X.format(p="")`, `f"{X.strip()}"`) reads
    what that string reads."""
    held = set(_FIELD.findall(text or ""))
    fields = ["{" + name + "}" for name in dict.fromkeys(used) if name not in held]
    return " ".join([text, *fields]) if text is not None else " ".join(fields) or None


def _names(node: ast.AST, constants: Mapping[str, str], folded: bool) -> Iterator[ast.Name]:
    """Each name under `node`, but those of a dict's keys, which a read through the dict
    never reads, and those a `replace` writes out (`_written`) where the value's text
    holds its result (`folded`: `node` stands in that text as `_text` or `_listed` made
    it, through `+`, a tuple, list or dict), since their text stands in their place."""
    if isinstance(node, ast.Name):
        yield node
    inner: Iterable[ast.AST] = ast.iter_child_nodes(node)
    kept = False
    written: Collection[int] = ()
    if isinstance(node, ast.Dict):
        inner, kept = node.values, folded
    elif isinstance(node, ast.Tuple | ast.List):
        inner, kept = node.elts, folded
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        kept = folded
    elif folded and isinstance(node, ast.Call) and _replaced(node, constants) is not None:
        written = {id(name) for name in _written(node, constants)}
    for child in inner:
        yield from (name for name in _names(child, constants, kept) if id(name) not in written)


def _written(node: ast.AST, constants: Mapping[str, str]) -> Iterator[ast.Name]:
    """The names of `constants` whose text `_replaced` writes out where `node` stands in a
    `replace` it makes: `node` as a name, each side of a concatenation, an f-string's
    field that is a name, and a `replace`'s receiver and replacement. A name in a field
    of another expression (`{X.strip()}`) is not written out."""
    if isinstance(node, ast.Name):
        if node.id in constants:
            yield node
    elif isinstance(node, ast.JoinedStr):
        for part in node.values:
            if isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                yield from _written(part.value, constants)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        yield from _written(node.left, constants)
        yield from _written(node.right, constants)
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _replaced(node, constants) is not None
    ):
        yield from _written(node.func.value, constants)
        yield from _written(node.args[1], constants)


def _in_place(text: str | None, name: str, constants: Mapping[str, str]) -> str | None:
    """`text` with the text `name` held before in place of its `{name}` field: a value
    built of the name it is assigned to (`X = X.strip()`, `X = X + "..."`) reads what
    that name read."""
    earlier = constants.get(name)
    return text if text is None or earlier is None else text.replace("{" + name + "}", earlier)


def _listed(node: ast.AST, constants: Mapping[str, str] | None = None) -> str | None:
    """A tuple or list of strings and names, or a dict's values, as one text, each name as
    the `{name}` field it stands for, so a read through the tuple or dict reads what each
    name's string reads, and each `replace` given `constants` made (`_replaced`); None for
    any other node, or one holding something else."""
    if isinstance(node, ast.Dict):
        elements = node.values
    elif isinstance(node, ast.Tuple | ast.List):
        elements = node.elts
    else:
        return None
    parts = [_part(element, constants) for element in elements]
    if not parts or None in parts:
        return None
    return " ".join(part for part in parts if part is not None)


def _strings(node: ast.AST) -> Iterator[str]:
    """Every string node under `node`, an f-string as one text."""
    for child in ast.walk(node):
        if isinstance(child, ast.JoinedStr | ast.Constant):
            text = _text(child)
            if text is not None:
                yield text


def _named_tables(node: ast.AST) -> Iterator[str]:
    """`FROM loom.<t>` for each `table="loom.<t>"` argument of a call under `node`."""
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            for k in child.keywords:
                value = k.value.value if isinstance(k.value, ast.Constant) else None
                if k.arg == "table" and isinstance(value, str) and _NAMED.match(value):
                    yield f"FROM {value}"


def _docstring(node: ast.AST) -> ast.AST | None:
    body = getattr(node, "body", None)
    if (
        isinstance(body, list)
        and body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[0]
    return None


def parse(name: str, path: str, source: str) -> Module:
    tree = ast.parse(source)
    module = Module(name, path, tree)
    package = name.rsplit(".", 1)[0]
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                module.modules[alias.asname or alias.name] = alias.name
        elif isinstance(stmt, ast.Assign | ast.AnnAssign):
            value = stmt.value
            if value is None:
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            text = _text(value, module.constants)
            if text is None:
                text = _listed(value, module.constants)
            folded = text is not None
            if text is None:
                text = " ".join([*_strings(value), *_named_tables(value)]) or None
            used = [found.id for found in _names(value, module.constants, folded)]
            built = _with_names(text, used)
            for target in (t.id for t in targets if isinstance(t, ast.Name)):
                whole = _in_place(built, target, module.constants)
                if whole is None:
                    continue
                # Whether it names a table is read from its own text, before the names its
                # value uses; a value with no text of its own built of the name keeps it.
                own = _in_place(text, target, module.constants)
                module.constants[target] = whole
                if own is None and target in used:
                    continue
                if hit := _NAMED.match(own or ""):
                    module.table_names[target] = hit[1]
                else:
                    module.table_names.pop(target, None)
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                for k in value.keywords:
                    given = (
                        _text(k.value, module.constants)
                        or _listed(k.value, module.constants)
                        or " ".join(_strings(k.value))
                    )
                    if k.arg is not None and given:
                        module.fields.setdefault((value.func.id, k.arg), []).append(given)

    def visit(node: ast.AST, fn: Function | None) -> None:
        skip = _docstring(node)
        for child in ast.iter_child_nodes(node):
            if child is skip:
                continue
            if isinstance(child, _SCOPES):
                inner = Function(name, child.name, child, fn, isinstance(node, ast.ClassDef))
                inner.typed = {**(fn.typed if fn else {}), **_typed(child)}
                module.functions.append(inner)
                visit(child, inner)
                continue
            if isinstance(child, ast.ImportFrom) and child.module is not None:
                base = child.module if child.level == 0 else f"{package}.{child.module}"
                for alias in child.names:
                    module.imported.setdefault(alias.asname or alias.name, (base, alias.name))
                continue
            if fn is not None:
                # An f-string's literal parts are read within its whole text, never apart: a
                # part after a formatted value holds a term without the FROM it follows.
                if isinstance(child, ast.JoinedStr | ast.Constant) and not isinstance(
                    node, ast.JoinedStr
                ):
                    text = _text(child)
                    if text is not None:
                        fn.texts.append(text)
                elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                    fn.names.add(child.id)
                elif isinstance(child, ast.Call):
                    _call(fn, child, module)
                elif (
                    isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id in fn.typed
                ):
                    fn.texts += module.fields.get((fn.typed[child.value.id], child.attr), [])
            visit(child, fn)

    visit(tree, None)
    return module


def _typed(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    """Each parameter of `node` annotated with a bare class name, and that name."""
    params = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    return {a.arg: a.annotation.id for a in params if isinstance(a.annotation, ast.Name)}


def _call(fn: Function, call: ast.Call, module: Module) -> None:
    func = call.func
    labelled = any(
        k.arg == "labelled" and isinstance(k.value, ast.Constant) and k.value.value is True
        for k in call.keywords
    )
    if isinstance(func, ast.Attribute):
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        target = module.modules.get(owner) or ".".join(module.imported.get(owner, ("", "")))
        if func.attr in _CONDITIONS and target.endswith("label_scope"):
            fn.fills |= func.attr in _FILLS
            fn.direct |= func.attr not in _FILLS
        if target.endswith("label_scope"):
            fn.plain |= func.attr == "every_row"
            fn.builds_scope |= func.attr == "LabelScope"
        if func.attr in _ORG_SCOPES and labelled:
            fn.direct = True
        if func.attr == "not_reserved_sql":
            fn.own_term = True
        if target:
            fn.calls.add((target, func.attr))
    elif isinstance(func, ast.Name):
        source, original = module.imported.get(func.id, ("", func.id))
        if original in _CONDITIONS and source.endswith("label_scope"):
            fn.fills |= original in _FILLS
            fn.direct |= original not in _FILLS
        if source.endswith("label_scope"):
            fn.plain |= original == "every_row"
            fn.builds_scope |= original == "LabelScope"
        if original in _ORG_SCOPES and labelled:
            fn.direct = True
        if original == "not_reserved_sql":
            fn.own_term = True
        fn.calls.add((source or module.name, original))


def _tables_of(text: str, named: dict[str, str]) -> set[str]:
    found = {m[1] for m in _FROM.finditer(text)}
    found |= {named[m[1]] for m in _FROM_NAME.finditer(text) if m[1] in named}
    return found & TABLES


def callees(fn: Function, by_key: dict[tuple[str, str], list[Function]]) -> list[Function]:
    """The functions `fn` calls: a module's own, or one nested in `fn` or in a function
    that encloses it. A call never names a method, or a function nested in another
    one, which a builtin, a parameter or a local of the same name would otherwise
    match."""
    enclosing: set[int] = set()
    scope: Function | None = fn
    while scope is not None:
        enclosing.add(id(scope))
        scope = scope.parent
    return [
        g
        for call in fn.calls
        for g in by_key.get(call, ())
        if (g.parent is None and not g.method) or id(g.parent) in enclosing
    ]


def analyse(modules: Iterable[Module], builders: Collection[str] = ()) -> dict[str, Module]:
    """Each function's tables and whether it is guarded, over `modules` together; a caller
    of a function `builders` names (`module:function`) reads that function's tables too."""
    index = {m.name: m for m in modules}
    for m in index.values():
        named: dict[str, str] = {}
        for alias, (source, original) in m.imported.items():
            table = index[source].table_names.get(original) if source in index else None
            if table is not None:
                named[alias] = table
        named |= m.table_names
        m.named = named
        # A module-level string names what it says and what the strings it uses say.
        reads = {name: _tables_of(text, named) for name, text in m.constants.items()}
        for alias, (source, original) in m.imported.items():
            if source in index and original in index[source].constants:
                reads.setdefault(alias, _tables_of(index[source].constants[original], named))
        changed = True
        while changed:
            changed = False
            for name, text in m.constants.items():
                for used in _FIELD.findall(text):
                    extra = reads.get(used, set()) - reads[name]
                    if extra:
                        reads[name] |= extra
                        changed = True
        for fn in m.functions:
            for text in fn.texts:
                fn.tables |= _tables_of(text, named)
                for used in _FIELD.findall(text):
                    fn.tables |= reads.get(used, set())
            for used in fn.names:
                if used in m.constants or used in m.imported:
                    fn.tables |= reads.get(used, set())
    for m in index.values():
        for fn in m.functions:
            fn.direct |= fn.fills and not _names_alone(fn, m, index)
    by_key: dict[tuple[str, str], list[Function]] = {}
    for m in index.values():
        for fn in m.functions:
            by_key.setdefault((m.name, fn.name), []).append(fn)
    functions = [fn for m in index.values() for fn in m.functions]
    called = {id(fn): callees(fn, by_key) for fn in functions}
    changed = True
    while changed:
        changed = False
        for fn in functions:
            for g in called[id(fn)]:
                if g.key in builders and not g.tables <= fn.tables:
                    fn.tables |= g.tables
                    changed = True
    changed = True
    while changed:
        changed = False
        for fn in functions:
            if not fn.guarded and (
                fn.direct
                or (fn.parent is not None and fn.parent.guarded)
                or any(
                    g.guarded and not g.tables
                    for g in called[id(fn)]
                    if (g.module, g.name) not in ROW_FILTERS
                )
            ):
                fn.guarded = True
                changed = True
    return index


_KEY_PLACE = re.compile(r"/\*key(?::\w+)?\*/")
_CONDITION_PLACE = re.compile(r"/\*(?:newest_)?label(?::\w+)?\*/")


def _names_alone(fn: Function, module: Module, index: dict[str, Module]) -> bool:
    """Whether the statements `fn` fills, as its own strings and the module strings they
    name show them, take the namespace names alone: a `/*key*/` place and no place of the
    whole condition. A statement built elsewhere and handed in shows no place, and counts
    as the whole condition."""

    def text(name: str) -> str | None:
        if name in module.constants:
            return module.constants[name]
        source, original = module.imported.get(name, ("", ""))
        return index[source].constants.get(original) if source in index else None

    texts = list(fn.texts)
    todo = list(fn.names) + [n for t in fn.texts for n in _FIELD.findall(t)]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen or (found := text(name)) is None:
            continue
        seen.add(name)
        texts.append(found)
        todo += _FIELD.findall(found)
    return any(_KEY_PLACE.search(t) for t in texts) and not any(
        _CONDITION_PLACE.search(t) for t in texts
    )


def own_term(fn: Function, module: Module) -> bool:
    """Whether a guarded function keeps a namespace term of its own on its tables: in its
    own strings, or in a module constant it names or that one of those names, however
    deep."""
    texts = list(fn.texts)
    todo = [n for n in fn.names if n in module.constants]
    todo += [n for t in fn.texts for n in _FIELD.findall(t) if n in module.constants]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        text = module.constants[name]
        texts.append(text)
        todo += [n for n in _FIELD.findall(text) if n in module.constants]
    return fn.own_term or any(_holds_term(t, module.named) for t in texts)


def _holds_term(text: str, named: dict[str, str]) -> bool:
    """Whether `text` holds a namespace term on a labelled read: a term counts unless it
    names no alias and every `FROM` and `JOIN` of its `SELECT` names a table without
    labels, as a directory row read beside the labelled ones does. Its `SELECT` is the
    nearest one before it within the parentheses that enclose it (else within the next
    ones out), and its sources are those of that `SELECT`'s own parentheses: a term after
    a subquery is the outer read's. A source names a table directly or through a name
    (`named`); a subquery or another name names none. A term after a join of a labelled
    table and one without labels counts."""
    group, outer = _groups(text)
    selects = [m.start() for m in _SELECT.finditer(text)]
    sources = [(m.start(), m[1] or named.get(m[2] or "")) for m in _SOURCE.finditer(text)]
    for term in OWN_TERM.finditer(text):
        g = group[term.start()]
        before = [at for at in selects if at < term.start()]
        while g and not any(group[at] == g for at in before):
            g = outer[g]
        start = max((at for at in before if group[at] == g), default=0)
        read = [t for at, t in sources if start <= at < term.start() and group[at] == g]
        unlabelled = bool(read) and all(t is not None and t not in TABLES for t in read)
        if text[term.start() - 1 : term.start()] == "." or not unlabelled:
            return True
    return False


def _groups(text: str) -> tuple[list[int], dict[int, int]]:
    """The parentheses that enclose each position of `text`, as a group number (0 outside
    every one, a new number at each `(` until its `)`), and the group each group is in."""
    at: list[int] = []
    outer: dict[int, int] = {}
    stack = [0]
    for ch in text:
        if ch == "(":
            outer[len(outer) + 1] = stack[-1]
            stack.append(len(outer))
        at.append(stack[-1])
        if ch == ")" and len(stack) > 1:
            stack.pop()
    return at, outer


# A module that can read a table, name one, or guard a read: the others are not parsed.
_RELEVANT = re.compile(
    r"\b(?:FROM|JOIN)\s+\(?\s*(?:loom\.|\{)|=\s*\"loom\.|label_scope|labelled=True",
    re.IGNORECASE,
)


def server_modules(root: Path) -> list[Module]:
    out = []
    for path in sorted((root / "server").rglob("*.py")):
        source = path.read_text()
        if _RELEVANT.search(source):
            out.append(parse(module_name(path, root), str(path.relative_to(root)), source))
    return out

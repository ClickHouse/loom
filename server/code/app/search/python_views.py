"""Keep slice reads and deletions with the class a Python method returns."""

from __future__ import annotations

import ast
import re

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search.factory_member import _wildcard
from server.code.app.search.priors import asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_callback import _known_prefix
from server.code.app.search.python_operations import _methods, _names_owner
from server.code.app.search.python_protocols import (
    _LOOKUP,
    _asked,
    _bases,
    _bindings,
    _consistent,
    _dependencies,
    _outline,
    _Owner,
)
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.receiver_methods import _calls, _method, _outline_source, _replaced
from server.code.app.search.related_methods import _eligible, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit

_ASSIGN = re.compile(
    r"(?<![\w.])([a-z_]\w*)\s*=\s*((?:\w+\.)?\w+)\([^()]*\)"
    r"(?=[.,;](?:\s|$)| (?:from|and|then) )"
)
_OPERATIONS = {"__getitem__", "__delitem__"}


def _usage(query: str, module: str, owner: str) -> tuple[str, ast.Call] | None:
    from server.code.app.search.function_question import _QUOTED_INPUT, asks_for_behavior_source

    # Preserve inline code while hiding quoted data that happens to name a variable.
    pieces = [_QUOTED_INPUT.sub("''", p) for p in query.split("`")]
    text = "".join(pieces)
    assignments = list(_ASSIGN.finditer(text))
    if (
        len(pieces) % 2 == 0
        or "#" in text
        or text.count("=") != 2
        or len(assignments) != 2
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or re.search(r"\b(?:setattr|delattr|eval|exec)\s*\(", text)
    ):
        return None
    first, second = assignments
    package = re.match(r" from (\w+(?:\.\w+)*)", text[first.end() :])
    if package and not any(
        ("." + path).endswith("." + package[1]) for path in (module, module.rpartition(".")[0])
    ):
        return None
    obj, view = first[1], second[1]
    receiver, _, method = second[2].partition(".")
    if (
        first[2] != owner
        or text[second.end()] not in ".,;"
        or receiver != obj
        or not method
        or not second[0].endswith("()")
        or any(re.search(r"[,*(\[]\s*$", text[: m.start()]) for m in assignments)
        or len(re.findall(rf"\b{owner}\b", text)) != 1
        or len(re.findall(rf"\b{view}\b", text)) != 3
        or len(re.findall(rf"\b{obj}\b", re.sub(rf"\b{obj}\?$", "", text))) != 2
    ):
        return None
    accesses = list(
        re.finditer(
            rf"(?<![\w.])(?:del\s+)?{view}\s*\[[\d:\s-]+\]"
            r"(?=[.,;?](?:\s|$)| (?:return|give|yield|and|then)\b)",
            text,
        )
    )
    if (
        len(accesses) != 2
        or accesses[0].start() < second.end()
        or not all(_asked(text, step) for step in accesses)
    ):
        return None
    steps = [m[0] for m in (*assignments, *accesses)]
    if any(p.strip() not in steps for p in pieces[1::2]):
        return None
    try:
        body = ast.parse("\n".join(steps)).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    match body:
        case [
            ast.Assign(value=ast.Call() as create),
            ast.Assign(value=ast.Call()),
            ast.Expr(value=ast.Subscript(slice=ast.Slice())),
            ast.Delete(targets=[ast.Subscript(slice=ast.Slice())]),
        ]:
            return method, create
    return None


def _function(unit: CodeUnit) -> ast.FunctionDef | None:
    source = "".join(source_lines(unit))
    if not source:
        return None
    fn = _method(unit.model_copy(update={"body": source}))
    if (
        isinstance(fn, ast.FunctionDef)
        and bool(fn.col_offset) == (unit.symbol.count("::") == 2)
        and not fn.args.kwonlyargs
        and _known_prefix(unit, source, fn)
    ):
        return fn
    return None


def _returned(fn: ast.FunctionDef) -> tuple[str, ast.Call] | None:
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match body:
        case [
            ast.Return(
                value=ast.Call(
                    func=ast.Name(id=name), args=[ast.Name(id="self")], keywords=[]
                ) as call
            )
        ]:
            if (
                len(fn.args.posonlyargs + fn.args.args) == 1
                and not binding_counts(ast.walk(fn))[name]
            ):
                return name, call
    return None


def _inside(owner: _Owner, unit: CodeUnit) -> bool:
    return owner.first < unit.start_line <= unit.end_line <= owner.last


def _dict_uses(fn: ast.FunctionDef) -> frozenset[ast.Name]:
    """Only these unshadowed built-ins can receive the mapping without calling a local method."""
    if {"dict", "len"} & binding_counts(ast.walk(fn)).keys():
        return frozenset()
    uses = set()
    for node in ast.walk(fn):
        match node:
            case (
                ast.Call(
                    func=ast.Attribute(
                        value=ast.Name(id="dict"), attr="update" | "__iter__" | "__setitem__"
                    ),
                    args=[ast.Name(id="self") as receiver, *_],
                )
                | ast.Call(
                    func=ast.Name(id="len"), args=[ast.Name(id="self") as receiver], keywords=[]
                )
                | ast.UnaryOp(op=ast.Not(), operand=ast.Name(id="self") as receiver)
                | ast.Compare(
                    ops=[ast.In() | ast.NotIn()], comparators=[ast.Name(id="self") as receiver]
                )
            ):
                uses.add(receiver)
    return frozenset(uses)


def _uses_local(fn: ast.FunctionDef, local: set[str]) -> bool:
    """A module helper can replace either class's methods without the receiver."""
    return any(
        isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in local
        for node in ast.walk(fn)
    )


def _stable(
    owner: _Owner,
    create: ast.Call,
    methods: dict[str, int],
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    names: set[str],
    classes: set[str],
    local: set[str],
) -> bool:
    """Check constructors and their local calls for writes to the selected methods."""
    from server.code.app.search.python_context_manager import _arguments

    bindings = _bindings(owner.cls)
    blocked = _LOOKUP | {"__new__"}
    decorated = {
        s.name for s in owner.cls.body if isinstance(s, ast.FunctionDef) and s.decorator_list
    }
    if (
        blocked & (bindings.keys() | methods.keys())
        or ("__init__" in bindings) != ("__init__" in methods)
        or decorated & names
        or writes_attribute(ast.walk(owner.cls), names | blocked)
    ):
        return False
    if "__init__" not in methods:
        accepts_data = {"dict", "list", "set", "MappingView", "ItemsView", "ValuesView", "KeysView"}
        return not create.args or (
            len(create.args) == 1
            and any(isinstance(b, ast.Name) and b.id in accepts_data for b in owner.cls.bases)
        )
    mapping = any(isinstance(b, ast.Name) and b.id == "dict" for b in owner.cls.bases)
    if mapping:
        hooks = {"__bool__", "__len__", "__contains__"}
        if hooks & (methods.keys() | bindings.keys()):
            return False
        names.update(hooks)
    protected = names | blocked | {name for name, target in bindings.items() if target}
    delegated: set[str] = set()
    pending = {"__init__"}
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        seen.add(name)
        if len(seen) > 12 or name in decorated or bindings.get(name) != name or name not in methods:
            return False
        unit = ranked[methods[name]]
        if (
            not _inside(owner, unit)
            or any(u.path == unit.path and unnumbered(u.symbol) == unit.symbol for u in hidden)
            or not (fn := _function(unit))
            or _uses_local(fn, local)
            or writes_attribute(ast.walk(fn), protected)
            or (name == "__init__" and _arguments(fn, create, bound=True) is None)
        ):
            return False
        uses = _dict_uses(fn) if mapping else frozenset()
        reads = _dependencies(fn, classes, builtin_uses=uses)
        if reads is None:
            return False
        calls = _calls(fn, include_discarded=True)
        if calls - bindings.keys() - delegated:
            return False
        if name == "__init__":
            # A callback cached from another object is bound to that object.
            for stmt in fn.body:
                match stmt:
                    case ast.Assign(
                        targets=[ast.Attribute(value=ast.Name(id="self"), attr=key)],
                        value=ast.Attribute(value=ast.Name(id=other)),
                    ) if other != "self":
                        delegated.add(key)
            protected.update(delegated)
        # A bare attribute read can invoke a descriptor or capture a method under a local alias.
        for key in reads & bindings.keys():
            target = bindings[key]
            if not target or key not in calls:
                return False
            names.update((key, target))
            if target not in seen:
                pending.add(target)
    return True


def _delete(
    cls: ast.ClassDef,
    methods: dict[str, int],
    module: dict[str, int],
    units: list[CodeUnit],
    ranked: list[CodeUnit],
    view: CodeUnit,
) -> int | None:
    if _bindings(cls).get("__delitem__") == "__delitem__":
        return methods.get("__delitem__")
    # A module function must already exist when the class assigns it.
    for stmt in cls.body:
        match stmt:
            case ast.Assign(targets=[ast.Name(id="__delitem__")], value=ast.Name(id=name)):
                index = module.get(name)
                alias = rf"    __delitem__ *= *{name} *"
                if (
                    index is not None
                    and ranked[index].end_line < view.start_line
                    and "__delitem__" not in methods
                    and name not in _bindings(cls)
                    and re.search(rf"(?m)^{alias}$", view.body)
                    and not any(
                        _replaced(u, {name: {}}, _OPERATIONS)
                        for u in units
                        if not re.fullmatch(alias, u.body.strip("\n"))
                    )
                ):
                    return index
    return None


def _known_bases(
    container: ast.ClassDef, view: _Owner, module: dict[str, int], units: list[CodeUnit]
) -> bool:
    # Only whole names can refer to a base. Documentation can mention a longer class name.
    bases = {b.id for b in view.cls.bases if isinstance(b, ast.Name)}
    relevant = [
        u
        for u in units
        if u.kind in {"file_header", "other"} and bases.intersection(re.findall(r"\w+", u.body))
    ]
    builtins: dict[str, dict[int, str]] = {
        b.id: {} for b in container.bases if isinstance(b, ast.Name)
    }
    unshadowed = {**builtins, "len": {}} if "dict" in builtins else builtins
    # The extractor can also return the class header as a standalone chunk.
    head = units[0]
    header = _outline_source(head).partition("\n")[0].strip()
    return (
        not container.keywords
        and len(container.bases) == len(builtins) <= 1
        and builtins.keys() <= {"dict", "list", "set", "object"}
        and not (bases | unshadowed.keys()) & module.keys()
        and not any(
            _replaced(u, unshadowed, _OPERATIONS)
            for u in units
            if not (u.start_line == head.start_line and header and u.body.strip() == header)
        )
        and _bases(view.cls, relevant, view.first)
    )


def _select(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    usage: tuple[str, ast.Call],
    windows: dict[str, tuple[int, int]],
) -> tuple[int, ...]:
    head = ranked[0]
    module = _methods(ranked, head.symbol.partition("::")[0])
    methods = _methods(ranked, head.symbol)
    accessor, create = usage
    entry = methods.get(accessor)
    if (
        entry is None
        or entry >= _POOL_KEEP
        or not (factory := _function(ranked[entry]))
        or not (returned := _returned(factory))
        or (index := module.get(returned[0])) is None
        or index == 0
        or not (root := _outline(head, hidden))
        or not (result := _outline(ranked[index], []))
    ):
        return ()
    container, view = _Owner(*root), _Owner(*result)
    units = [u for u in (*ranked, *hidden) if u.path == head.path]
    names = _OPERATIONS | {accessor}
    readers = _methods(ranked, ranked[index].symbol)
    classes = {container.cls.name, view.cls.name}
    local = {
        bare_name(unnumbered(u.symbol))
        for u in units
        if u.kind == "function" and u.symbol.count("::") == 1
    }
    counts = binding_counts(ast.walk(view.cls))
    if (
        any(u.kind in {"other", "file_header"} and _wildcard(u) for u in units)
        or not _known_bases(container.cls, view, module, units)
        or not _inside(container, ranked[entry])
        or _bindings(container.cls).get(accessor) != accessor
        or _bindings(view.cls).get("__getitem__") != "__getitem__"
        or any(counts[n] != 1 for n in _OPERATIONS)
        or not _stable(container, create, methods, ranked, hidden, names, classes, local)
        or not _stable(view, returned[1], readers, ranked, hidden, names, classes, local)
        or not _consistent({head.symbol: container, ranked[index].symbol: view}, units, names)
    ):
        return ()
    read = readers.get("__getitem__")
    delete = _delete(view.cls, readers, module, units, ranked, ranked[index])
    if read is None or delete is None:
        return ()
    for i in (read, delete):
        unit = ranked[i]
        if (
            not (fn := _function(unit))
            or len(fn.args.posonlyargs + fn.args.args) != 2
            or writes_attribute(ast.walk(fn), names | _LOOKUP)
            or (unit.symbol.count("::") == 2 and not _inside(view, unit))
        ):
            return ()
        # A call or descriptor read on the view could change the later deletion.
        if i == read:
            reads = _dependencies(fn, classes)
            if (
                reads is None
                or reads & counts.keys()
                or _calls(fn, include_discarded=True)
                or _uses_local(fn, local)
            ):
                return ()
        if ast.get_docstring(fn) is not None and len(fn.body) > 1:
            start = unit.start_line + fn.body[1].lineno - 1
            if unit.start_line < start <= unit.end_line:
                windows[unit.unit_id] = (start, unit.end_line)
    selected = (entry, index, read, delete)
    if max(selected) >= _POOL_KEEP or any(ranked[i].via != "both" for i in selected):
        return ()
    return selected


def place_python_views(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> list[CodeUnit]:
    """Group the named method with the returned class and both slice implementations."""
    from server.code.app.search.function_question import group_subject

    if (
        not ranked
        or "del " not in query
        or not query.endswith("?")
        or len(query) > 2048
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or len(st.definition_rows) != 1
        or st.result.path_prefix
        or st.imported_id
        or st.supporting_ids
    ):
        return ranked
    head = ranked[0]
    query = " ".join(query.split())
    module, _, owner = head.symbol.partition("::")
    budget = st.result.budget
    windows: dict[str, tuple[int, int]] = {}
    if (
        head.kind != "class_skeleton"
        or not production_source(head)
        or is_generated_file(head.path)
        or st.definition_rows[0].get("ambiguous_scope")
        or str(st.definition_rows[0].get("chunk_id")) != head.unit_id
        or not _eligible(st, ranked, query)
        or (budget is not None and not budget.allows(1))
        or not (usage := _usage(query, module, owner))
        or not _names_owner(ranked, hidden, module, owner, query)
        or not (selected := _select(ranked, hidden, usage, windows))
        or (budget is not None and not budget.left_ms())
        or not group_subject(
            query, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)
        )
    ):
        return ranked
    mentioned = set(re.findall(r"\b\w+\b", query))
    reserved = tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if i not in (0, selected[0]) and bare_name(unnumbered(u.symbol)) in mentioned
    )
    if reserved and reserved[0] < SEARCH_MAX_RESULTS:
        return ranked
    placed = _place(st, ranked, query, hidden, selected, priority=(0, *selected), reserved=reserved)
    if placed is not ranked:
        st.direct_sources = ranked, frozenset((head.unit_id, ranked[selected[0]].unit_id))
        st.result_windows = dict(windows)
    return placed

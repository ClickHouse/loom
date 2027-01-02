"""Select operations tied to one Python receiver in inline examples."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search import public_import
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_callback import _known_prefix
from server.code.app.search.python_local_helpers import _exported, _local_method, _supplied
from server.code.app.search.python_operations import _methods, _names_owner
from server.code.app.search.ranked_python import plain_function, production_source, source_lines
from server.code.app.search.receiver_methods import (
    _OVERRIDES,
    _calls,
    _consistent_outlines,
    _Function,
    _outline_class,
    _outline_source,
    _overload,
    _unchanged,
)
from server.code.app.search.related_methods import _eligible, _order, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.py_member_reads import _binding_nodes
from server.code.domain.units import CodeUnit, budget_units
from server.code.store.index import CodeRepo


class _Example(NamedTuple):
    owner: str
    create: ast.Call | None
    calls: dict[str, ast.Call]
    subject: str


def _binding(parts: list[str]) -> tuple[int, str, str, ast.Call | None] | None:
    matches: list[tuple[int, str, str, ast.Call | None]] = []
    for i in range(1, len(parts), 2):
        text = parts[i].strip()
        if assigned := re.fullmatch(r"([a-z_]\w*)\s*=\s*((?:\w+\.)*[A-Z]\w*)\s*\(.*\)", text):
            match ast.parse(text).body:
                case [ast.Assign(targets=[ast.Name(id=name)], value=ast.Call() as call)] if (
                    name == assigned[1] and ast.get_source_segment(text, call.func) == assigned[2]
                ):
                    matches.append((i, name, assigned[2], call))
                case _:
                    return None
        elif (
            (decorated := re.match(r"@([a-z_]\w*)\.\w+\(", text))
            and i + 2 < len(parts)
            and re.fullmatch(r" on (?:an? |the )?", parts[i + 1])
            and re.fullmatch(r"[A-Z]\w*", parts[i + 2])
        ):
            matches.append((i, decorated[1], parts[i + 2], None))
    return matches[0] if len(matches) == 1 else None


def may_read_receiver(query: str) -> bool:
    """Qualified constructors always need their module checked before grouping."""
    if not (
        0 < len(query) <= 2048
        and query.rstrip().endswith("?")
        and "." in query
        and query.count("`") >= 4
    ):
        return False
    try:
        example = _example(" ".join(query.split()))
    except (SyntaxError, ValueError, RecursionError):
        return False
    return bool(example and example.create and example.owner.count(".") == 1)


def _item(node: ast.expr, receiver: str) -> ast.Call | None:
    # A projection after the subscript still reads the original object.
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id == receiver:
                return ast.Call(func=node.value, args=[node.slice], keywords=[])
            return None
        node = node.value
    return None


def _example(query: str) -> _Example | None:
    from server.code.app.search.function_question import _QUOTED_INPUT, asks_for_behavior_source

    parts = query.split("`")
    prose = " ".join(parts[::2])
    if (
        len(parts) % 2 == 0
        or not 5 <= len(parts) <= 33
        or "``" in query
        or "#" in query
        or any(re.search(r"""[='"]\s*$""", part) for part in parts[:-1:2])
        or re.search(r"\b(?:setattr|delattr|exec|eval|mock|patch)\b", query)
        or not asks_for_implementation(prose)
        or not asks_for_behavior_source(query)
        or not (binding := _binding(parts))
    ):
        return None
    start, name, owner, create = binding
    target = owner.rpartition(".")[2]
    if (
        re.search(rf"\b(?:{name}|{target})\b", prose)
        or len(re.findall(rf"\b{target}\b", query)) != 1
        or ("." in owner and len(re.findall(rf"\b{owner.partition('.')[0]}\b", query)) != 1)
        or (create and any(isinstance(n, ast.NamedExpr) for n in ast.walk(create)))
    ):
        return None
    calls: dict[str, ast.Call] = {}
    for i in range(1, len(parts), 2):
        text = parts[i].strip()
        # A literal key in an input is not a request for a namesake function.
        parts[i] = _QUOTED_INPUT.sub("''", text)
        if (
            i > start
            and (other := re.match(r"([a-z_]\w*)\s*(?:\[|\.\w+\s*\()", text))
            and other[1] != name
        ):
            return None
        if (create and i == start) or not re.search(rf"\b{name}\b", text):
            continue
        if i < start or re.match(r"\s*[-+*/%@&|^<>]*=(?!=)", parts[i + 1]):
            return None
        node = ast.parse(text.removeprefix("@") if i == start else text, mode="eval").body
        uses = [n for n in ast.walk(node) if isinstance(n, ast.Name) and n.id == name]
        if len(uses) != 1:
            return None
        # Passing the object as an option is not another method call on it.
        if isinstance(node, ast.Call) and any(
            isinstance(n, ast.keyword) and n.arg and n.value is uses[0] for n in ast.walk(node)
        ):
            continue
        rest = "".join(parts[i + 1 :: 2])
        if i != start and not re.split(r"(?<=[.?!])\s+", rest, maxsplit=1)[0].endswith("?"):
            return None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.value is uses[0]
        ):
            if node.func.attr in calls or node.func.attr.startswith("__"):
                return None
            calls[node.func.attr] = node
        elif create and (item := _item(node, name)):
            # The subscript parses as a read even when the surrounding
            # prose asks about assignment or deletion.
            if not re.search(r"\bwhat (?:does|will|would)\s*$", parts[i - 1], re.I) or not re.match(
                r"\s+(?:return|contain|hold|yield|produce|give|evaluate to|raise)\b",
                parts[i + 1],
                re.I,
            ):
                return None
            calls["__getitem__"] = item
        else:
            return None
    if calls.keys() == {"__getitem__"} and create:
        calls = {"__init__": create, **calls}
    elif len(calls) != 2 or "__getitem__" in calls:
        return None
    return _Example(owner, create, calls, "`".join(parts))


_DISPATCH_HOOKS = _OVERRIDES | {"__getattr__", "__init_subclass__"}


def _owner(ranked: list[CodeUnit], hidden: list[CodeUnit], example: _Example) -> int | None:
    prefix, _, name = example.owner.rpartition(".")
    owners = [
        i
        for i, u in enumerate((*ranked, *hidden))
        if u.kind in {"class_skeleton", "function"}
        and u.symbol.count("::") == 1
        and bare_name(unnumbered(u.symbol)) == name
        and production_source(u, methods=True)
    ]
    if len(owners) != 1 or owners[0] >= min(len(ranked), _POOL_KEEP):
        return None
    idx = owners[0]
    outline = ranked[idx]
    module = outline.symbol.partition("::")[0]
    source = outline.path.removeprefix("src/").removesuffix(".py")
    # Only consider inheritance when both methods are named and the
    # example supplies a qualified constructor.
    direct = not prefix or not example.create or "__getitem__" in example.calls
    bases = "" if direct else r"[\w., \[\]]*"
    if (
        outline.kind != "class_skeleton"
        or outline.via != "both"
        or outline.granularity != "unit"
        or len(outline.body) > MAX_BODY_CHARS
        or is_generated_file(outline.path)
        or (prefix and prefix not in {source, source.rpartition("/")[0]})
        or not re.fullmatch(
            rf"class {name}(?:\({bases}\))?:\s*", _outline_source(outline).partition("\n")[0]
        )
        or not _names_owner([outline, *ranked], hidden, module, name, name)
    ):
        return None
    # A second package boundary needs another export resolution.
    if prefix and ("." in prefix or outline.path.endswith("/__init__.py")):
        return None
    return idx


def _local_bases(source: str, owner: str) -> bool:
    """An imported or rebound base can hide a hook under a different name."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return False
    counts = binding_counts(_binding_nodes(tree))
    known = set() if counts["object"] else {"object"}
    markers = {"typing": "Generic", "abc": "ABC"}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                local = item.asname or item.name
                if counts[local] != 1:
                    continue
                if isinstance(node, ast.Import):
                    if item.name in markers:
                        known.add(f"{local}.{markers[item.name]}")
                elif not node.level and markers.get(node.module or "") == item.name:
                    known.add(local)
        if (
            not isinstance(node, ast.ClassDef)
            or counts[node.name] != 1
            or node.decorator_list
            or node.keywords
        ):
            continue
        # A local class is usable only after all its own bases are known.
        for expr in node.bases:
            base = expr.value if isinstance(expr, ast.Subscript) else expr
            if isinstance(base, ast.Name) and base.id in known:
                continue
            if (
                isinstance(base, ast.Attribute)
                and isinstance(base.value, ast.Name)
                and f"{base.value.id}.{base.attr}" in known
            ):
                continue
            break
        else:
            known.add(node.name)
    return owner in known


async def _verified_owner(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    rows: list[CodeUnit],
    outline: CodeUnit,
    example: _Example,
) -> bool:
    package, _, name = example.owner.rpartition(".")
    if not package:
        return True
    related = frozenset({"__init__", *example.calls, *_DISPATCH_HOOKS})
    entry = outline.path.rpartition("/")[0] + "/__init__.py"
    direct = outline.path in {f"{package}.py", f"src/{package}.py"}
    # The index can omit a later assignment in either file.
    if not direct and entry.removeprefix("src/") != f"{package}/__init__.py":
        return False
    if (direct or any(u.path == entry for u in rows)) and not _exported(
        outline, rows, package, name, related
    ):
        return False
    names = {outline.symbol + "::" + op for op in {"__init__", *example.calls}}
    units = [
        u.model_copy(update={"body": "".join(source_lines(u))})
        for u in rows
        if u.path == outline.path and u.symbol in names
    ]
    if len(units) != len(names):
        return False
    if direct:
        packages: set[str] = set()
        shadows = public_import._module_paths(package) - {outline.path}
    else:
        method = bare_name(units[0].symbol)
        plan = public_import._plan((package, f"{name}.{method}"), [units[0]])
        if not plan or plan.packages != {entry}:
            return False
        packages, shadows = plan.packages, plan.shadows

    def match(texts: dict[str, str]) -> str | None:
        if not direct:
            other = [u for u in rows if u.path != entry]
            if not _exported(outline, other, package, name, related, initializer=texts[entry]):
                return None
        source = texts[outline.path]
        # Matching lines alone can survive a later assignment to the class or a method.
        if (
            public_import._matches_lines(units, source, source.count("\n") + 1)
            and public_import.callback_methods(
                source, units, direct=True, hooks=frozenset(_DISPATCH_HOOKS)
            )
            and _local_bases(source, name)
        ):
            return outline.symbol
        return None

    check = public_import.RankedSources(packages, {outline.path}, shadows, match)
    return await public_import._ranked_export(repo, org, ns, st, check) == outline.symbol


def _direct(unit: CodeUnit, call: ast.Call | None) -> ast.FunctionDef | None:
    if not (fn := plain_function(unit, [])):
        return None
    # A copied docstring or comment can precede the physical lines.
    # An unaccounted decorator can change dispatch.
    source = "".join(source_lines(unit))
    prefix = unit.body[: -len(source)]
    if not _known_prefix(unit, source, fn) and any(
        line.strip() and not line.lstrip().startswith("#") for line in prefix.splitlines()
    ):
        return None
    args = fn.args.posonlyargs or fn.args.args
    if (
        not args
        or args[0].arg != "self"
        or binding_counts(ast.walk(fn))["self"] != 1
        or any(namespace_access(n) for n in ast.walk(fn))
        or writes_attribute(ast.walk(fn), {"__class__"})
        or (call and _supplied(fn, call, bound=True) is None)
    ):
        return None
    return fn


def _base_hooks(header: str, rows: list[CodeUnit], unresolved: set[str]) -> bool:
    bases = set(re.findall(r"\w+", header.partition("(")[2]))
    # An inherited helper can write the next method just like a dispatch hook.
    hooks = _DISPATCH_HOOKS | unresolved
    seen: set[str] = set()
    for _ in range(3):
        parents: set[str] = set()
        for row in rows:
            owner, _, member = unnumbered(row.symbol).rpartition("::")
            if member in hooks and bare_name(owner) in bases:
                return True
            if row.kind != "class_skeleton" or member not in bases:
                continue
            if len(row.body) > MAX_BODY_CHARS or any(h in row.body for h in hooks):
                return True
            parent = _outline_source(row).partition("\n")[0].partition("(")[2]
            parents.update(re.findall(r"\w+", parent))
        seen.update(bases)
        bases = parents - seen
        if not bases:
            return False
    # A deeper visible hierarchy needs more evidence than this placement reads.
    return True


def _local_init(fn: _Function) -> bool:
    """A base initializer could install different methods on the instance."""
    args = {arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    for step in fn.body:
        if not isinstance(step, ast.Assign) or len(step.targets) != 1:
            return False
        target = step.targets[0]
        if not (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
        ):
            return False
        value = step.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in {"list", "tuple", "dict", "set", "frozenset"}
            and len(value.args) == 1
            and not value.keywords
        ):
            value = value.args[0]
        if not isinstance(value, ast.Name) or value.id not in args or value.id == "self":
            return False
    return True


def _members(
    ranked: list[CodeUnit], hidden: list[CodeUnit], idx: int, example: _Example
) -> tuple[tuple[int, ...], set[int]] | None:
    outline = ranked[idx]
    positions = [i for i, u in enumerate(ranked) if u.path == outline.path]
    local = [ranked[i] for i in positions]
    methods = _methods(local, outline.symbol)
    required = {"__init__": example.create, **example.calls}
    if not required.keys() <= methods.keys():
        return None
    # A short page may fit only the higher-ranked operation.
    selected = tuple(sorted(positions[methods[n]] for n in example.calls))
    if (
        max(selected) >= _POOL_KEEP
        or any(ranked[i].via != "both" for i in selected)
        or ("__getitem__" in example.calls and idx >= _FIRST_PAGE)
        or ("__getitem__" not in example.calls and 0 not in selected)
        or (idx >= _FIRST_PAGE and "." not in example.owner)
    ):
        return None
    # The method chunk can start at def even when the outline retains a decorator.
    source = _outline_source(outline)
    cls = _outline_class(source, bare_name(outline.symbol))
    if not cls:
        return None
    # Only a later implementation replaces an overload declaration.
    pending = set(required)
    for stmt in cls.body:
        if not isinstance(stmt, ast.FunctionDef) or stmt.name not in required:
            continue
        if not stmt.decorator_list:
            pending.discard(stmt.name)
        elif not _overload(stmt, pending):
            return None
    checked = [methods[n] for n in required]
    symbols = {local[i].symbol for i in checked}
    if any(
        u.path == outline.path and unnumbered(u.symbol) in symbols for u in hidden
    ) or not _consistent_outlines(local + hidden, hidden, {outline.symbol}, checked):
        return None
    chain: list[_Function] = []
    for name, call in required.items():
        if not (fn := _direct(local[methods[name]], call)):
            return None
        chain.append(fn)
    helpers = set().union(*(_calls(fn, include_discarded=True) for fn in chain))
    header = source.partition("\n")[0]
    if "(" in header and not header.endswith(("():", "(object):")):
        if (
            not _local_init(chain[0])
            or _base_hooks(header, ranked + hidden, helpers - methods.keys())
            or any(
                isinstance(n, ast.Name) and n.id == "super" for fn in chain for n in ast.walk(fn)
            )
        ):
            return None
    # The initializer is already in the chain. A lookup can construct another
    # instance through self.__class__ without replacing the receiver.
    slots = {n: [i] for n, i in methods.items() if n != "__init__"}
    if not _unchanged(local, slots, chain, hidden, read_method=_local_method):
        return None
    keep = {positions[methods[n]] for n in helpers & methods.keys()}
    return selected, {i for i in keep if i < _FIRST_PAGE}


def _affordable(ranked: list[CodeUnit], order: list[int], later: set[int]) -> bool:
    """A longer page must still afford each named result at its original rank."""

    def cost(unit: CodeUnit) -> tuple[int, int]:
        # A short body can pay for part of the next body after reserving cards.
        _, card = budget_units([unit], 0, bodies="none")
        _, minimum = budget_units([unit], card)
        return card, minimum

    cards = minimum = 0
    for i, j in enumerate(order[: max(later) + 1]):
        if i in later and (cards > 0 or minimum > 0):
            return False
        if i != j:
            old_card, old_min = cost(ranked[i])
            new_card, new_min = cost(ranked[j].model_copy(update={"score": ranked[i].score}))
            cards += new_card - old_card
            minimum += new_min - old_min
    return True


async def place_bound_operations(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
) -> list[CodeUnit]:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import group_subject

    if (
        not ranked
        or not ranked[0].path.endswith(".py")
        or "`" not in query
        or ("=" not in query and "@" not in query)
    ):
        return ranked
    query = " ".join(query.split())
    budget = st.result.budget
    if (
        not query.endswith("?")
        or len(query) > 2048
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or st.result.path_prefix
        or st.imported_id
        or st.supporting_ids
        or any(row.get("ambiguous_scope") for row in st.definition_rows)
        or (budget is not None and not budget.allows(1))
        or not _eligible(st, ranked, query, fixed=_FIRST_PAGE)
    ):
        return ranked
    try:
        example = _example(query)
    except (SyntaxError, ValueError, RecursionError):
        return ranked
    if (
        not example
        or (idx := _owner(ranked, hidden, example)) is None
        or not (members := _members(ranked, hidden, idx, example))
        or (budget is not None and not budget.left_ms())
    ):
        return ranked
    selected, keep = members
    if not group_subject(
        example.subject, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)
    ):
        return ranked
    ids = {str(r["chunk_id"]) for r in st.definition_rows}
    # Preserve the positions of namesakes too, but an input string alone
    # does not make a namesake an explicitly requested operation.
    names = set(re.findall(r"\b\w+\b", query))
    keep.update(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if i not in selected and bare_name(unnumbered(u.symbol)) in names
    )
    explicit = called_names(example.subject)
    explicit.update(re.findall(r"`(?:\w+\.)*(\w+)`", example.subject))
    initializer = ranked[idx].symbol + "::__init__" if example.create else None
    direct = {
        i
        for i, u in enumerate(ranked[:SEARCH_MAX_RESULTS])
        if u.unit_id in ids
        or (
            i not in selected
            and (u.symbol == initializer or bare_name(unnumbered(u.symbol)) in explicit)
        )
    }
    # Keep the whole prefix through a direct result already on the first page.
    direct.update(i for i in (*selected, idx) if i < _FIRST_PAGE)
    fixed = 1 + max((i for i in direct if i < _FIRST_PAGE), default=0)
    keep.update(direct)
    # An impossible placement must not spend the import budget or mark the search partial.
    reserved = tuple(keep)
    order = _order(ranked, selected, example.subject, fixed, reserved=reserved)
    later = {i for i in direct if i >= _FIRST_PAGE}
    if not order or (later and not _affordable(ranked, order, later)):
        return ranked
    if not await _verified_owner(repo, org, ns, st, ranked + hidden, ranked[idx], example) or (
        budget is not None and not budget.left_ms()
    ):
        return ranked
    placed = _place(st, ranked, example.subject, hidden, selected, fixed=fixed, reserved=reserved)
    if placed is not ranked:
        st.group_question = example.subject
        # A longer page may have fit a promoted body at its original rank.
        keep.update(selected)
        st.direct_sources = (
            ranked,
            frozenset(ranked[i].unit_id for i in keep if i < SEARCH_MAX_RESULTS),
        )
    return placed

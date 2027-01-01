"""Follow a class decorator to the state hook it installs in a sibling module."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

from loom.file_intent import paired_locations
from loom.file_lookups import _body, _function, _params
from loom.file_validators import _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_PICKLE = re.compile(r"\b(?:pickles?|unpickling|__setstate__)\b", re.I)
_CONTEXT = frozenset(
    (
        "i i'm am loading reading unpickling an a the old older legacy pickle pickles of for "
        "have has with dict dictionary mapping state"
    ).split()
)
_INSTALL = re.compile(
    r"(?:(?:@|it|class) )?(?:opts? (?:in|into)|appl(?:y|ies)|(?:enable|register|use|install)s?) "
    r"(?:pickle )?(?:compatibility|decorator|hook|__setstate__|"
    r"support for (?:dict|dictionary|mapping|format))"
    r"(?: (?:on|for) @)?"
)
_RESTORE = re.compile(
    r"(?:(?:(?:restore|state|pickle|restoration) )?(?:hook|loader|__setstate__) )?"
    r"(?:checks?|validates?|verif(?:y|ies)) (?:(?:dict|dictionary|state|mapping) )?"
    r"(?:keys|field names) "
    r"(?:before|and(?: then)?) (?:assign(?:ing|s)?|set(?:ting|s)?|restor(?:ing|es?)) "
    r"(?:fields|values)"
    r"(?: in (?:declaration |field )?order)?"
)


def hook_request(catalog: FileCatalog, query: str) -> str:
    """Bind a single class to two positive location requests."""
    if len(query) > 256 or not _PICKLE.search(query) or not (pair := paired_locations(query)):
        return ""
    names = {
        w
        for w in re.findall(r"\w+", query)
        if any(d.kind == "class" for d in catalog._owners.get(w, ()))
    }
    if len(names) != 1:
        return ""
    name = names.pop()
    rows = catalog._matches(name)
    if len(rows) != 1 or not rows[0].path.endswith(".py") or "/" not in rows[0].path:
        return ""
    if pair.report and (
        not re.fullmatch(r"[a-zA-Z0-9_ ']+", pair.report)
        or any(w != name and w.lower() not in _CONTEXT for w in pair.report.split())
    ):
        return ""
    actions = []
    for step in pair[1:]:
        text = re.sub(r"\b" + re.escape(name) + r"\b", "@", step).lower()
        head = re.match(r"(?:where|which (?:file|module)) ", text)
        if not head:
            return ""
        actions.append(re.sub(r"\b(?:does|the|this|that|its) ", "", text[head.end() :]))
    left, right = actions
    if "format" in left and not re.search(r"\b(?:dict|dictionary|mapping)\b", pair.report, re.I):
        return ""
    return name if _INSTALL.fullmatch(left) and _RESTORE.fullmatch(right) else ""


_BUILTINS = {"*", "set", "dict", "object", "zip", "isinstance", "TypeError", "ValueError"}


def _dataclasses(tree: ast.Module, op: str, ref: ast.expr, before: int) -> str:
    """Resolve an imported standard operation, including a direct or module alias."""
    for stmt in tree.body:
        if stmt.lineno >= before:
            break
        if isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == "dataclasses":
            for alias in stmt.names:
                if alias.name == op and (alias.asname or alias.name) == _name(ref):
                    return _name(ref)
        if isinstance(stmt, ast.Import) and isinstance(ref, ast.Attribute) and ref.attr == op:
            for alias in stmt.names:
                if alias.name == "dataclasses" and (alias.asname or alias.name) == _name(ref.value):
                    return _name(ref.value)
    return ""


def _rejects(body: list[ast.stmt]) -> bool:
    match body:
        case [ast.Raise(ast.Call(ast.Name("TypeError" | "ValueError"), _, []), None)]:
            return True
        case [
            ast.Assign([ast.Name(msg)], ast.JoinedStr() | ast.Constant()),
            ast.Raise(ast.Call(ast.Name("TypeError" | "ValueError"), [ast.Name(arg)], []), None),
        ]:
            return msg == arg
    return False


def _ordered_keys(branch: ast.stmt, columns: str, state: str) -> bool:
    match branch:
        case ast.If(
            test=ast.Call(ast.Name("isinstance"), [ast.Name(subject), ast.Name("dict")], []),
            body=[
                ast.Assign(
                    [ast.Name(labels)],
                    ast.ListComp(
                        ast.Attribute(ast.Name(item), "name"),
                        [ast.comprehension(ast.Name(col), ast.Name(fields), [], 0)],
                    ),
                ),
                ast.If(
                    test=ast.Compare(
                        ast.Call(ast.Attribute(ast.Name(mapping), "keys"), [], []),
                        [ast.NotEq()],
                        [ast.Call(ast.Name("set"), [ast.Name(keys)], [])],
                    ),
                    body=reject,
                    orelse=[],
                ),
                ast.Assign(
                    [ast.Name(result)],
                    ast.ListComp(
                        ast.Subscript(ast.Name(source), ast.Name(index)),
                        [ast.comprehension(ast.Name(key), ast.Name(names), [], 0)],
                    ),
                ),
            ],
            orelse=[],
        ):
            return (
                subject == mapping == result == source == state
                and fields == columns
                and labels == keys == names
                and item == col
                and index == key != state
                and _rejects(reject)
            )
    return False


def _assigns(loop: ast.stmt, columns: str, obj: str, state: str) -> bool:
    match loop:
        case ast.For(
            target=ast.Tuple([ast.Name(col), ast.Name(value)]),
            iter=ast.Call(
                ast.Name("zip"),
                [ast.Name(fields), ast.Name(values)],
                [ast.keyword("strict", ast.Constant(True))],
            ),
            body=[
                ast.Expr(
                    ast.Call(
                        ast.Attribute(ast.Name("object"), "__setattr__"),
                        [ast.Name(target), ast.Attribute(ast.Name(field), "name"), ast.Name(item)],
                        [],
                    )
                )
            ],
            orelse=[],
        ):
            return (fields, values, target, field, item) == (columns, state, obj, col, value)
    return False


def _restores(tree: ast.Module, fn: ast.FunctionDef) -> bool:
    params = _params(fn)
    if len(params) != 2 or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)):
        return False
    obj, state = params
    match _body(fn):
        case [ast.Assign([ast.Name(columns)], ast.Call(ref, [ast.Name(subject)], [])), guard, loop]:
            module = _dataclasses(tree, "fields", ref, fn.lineno)
            local = _bindings(fn)
            return (
                bool(module)
                and _bindings(tree)[module] == 1
                and not local.keys() & (_BUILTINS | {module})
                and local[state] == 2
                and all(n == state or count == 1 for n, count in local.items())
                and obj == subject
                and _ordered_keys(guard, columns, state)
                and _assigns(loop, columns, obj, state)
            )
    return False


def _installs(catalog: FileCatalog, tree: ast.Module, path: str, name: str) -> bool:
    bindings = _bindings(tree)
    if bindings[name] != 1 or bindings.keys() & _BUILTINS:
        return False
    decorator = _function(catalog, tree, path, name)
    if not decorator:
        return False
    match _body(decorator):
        case [
            ast.Assign([ast.Attribute(ast.Name(owner), "__setstate__")], ast.Name(loader)),
            ast.Return(ast.Name(result)),
        ] if _params(decorator) == (owner,) and result == owner and loader != owner:
            fn = _function(catalog, tree, path, loader)
            return bindings[loader] == 1 and fn is not None and _restores(tree, fn)
    return False


def _decorator(tree: ast.Module, cls: ast.ClassDef, names: Counter[str]) -> tuple[str, str] | None:
    # The outermost decorator runs last, after dataclass has built the class.
    if len(cls.decorator_list) != 2 or cls.bases or cls.keywords or _bindings(cls)["__setstate__"]:
        return None
    wrapper, inner = cls.decorator_list
    if isinstance(inner, ast.Call) and (
        inner.args or any(not isinstance(kw.value, ast.Constant) for kw in inner.keywords)
    ):
        return None
    ref = inner.func if isinstance(inner, ast.Call) else inner
    module = _dataclasses(tree, "dataclass", ref, cls.lineno)
    alias = _name(wrapper)
    if not module or not alias or names["*"]:
        return None
    if any(names[n] != 1 for n in (module, alias, cls.name)):
        return None
    for stmt in tree.body:
        if stmt.lineno >= cls.lineno:
            break
        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 1
            and stmt.module
            and "." not in stmt.module
        ):
            for item in stmt.names:
                if (item.asname or item.name) == alias:
                    return stmt.module, item.name
    return None


def _changes_hook(tree: ast.Module) -> bool:
    # Calls that mutate an attribute have no store or delete node for _bindings.
    for node in ast.walk(tree):
        match node:
            case ast.Call(
                ast.Name("setattr" | "delattr") | ast.Attribute(_, "setattr" | "delattr"),
                [_, ast.Constant("__setstate__"), *_],
            ):
                return True
    return False


def hook_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[str, tuple[str, str]]:
    """Keep only receipt names and paths after checking the three declarations."""
    helpers = {
        p
        for p, s in sources.items()
        if "__setstate__" in s and "__setattr__" in s and "dataclasses" in s
    }
    if not helpers:
        return {}
    directories = {p.rpartition("/")[0] for p in helpers}
    owners = {
        p
        for p, s in sources.items()
        if p.rpartition("/")[0] in directories and "dataclasses" in s and "@" in s and "class " in s
    }
    if not owners:
        return {}
    paths = owners | helpers
    if len(paths) > 24 or sum(len(sources[p]) for p in paths) > 512 * 1024:
        return {}
    try:
        for path in paths:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}
    sites = {}
    checked: dict[tuple[str, str], bool] = {}
    for path in owners:
        names = _bindings(trees[path])
        if names["__setstate__"] or _changes_hook(trees[path]):
            continue
        for cls in trees[path].body:
            if not isinstance(cls, ast.ClassDef) or len(cls.decorator_list) != 2:
                continue
            rows = catalog._matches(cls.name)
            if len(rows) != 1 or rows[0].kind != "class" or rows[0].path != path:
                continue
            if rows[0].qualified != path[:-3].replace("/", ".") + "::" + cls.name:
                continue
            if (rows[0].start, rows[0].end) != (cls.lineno, cls.end_lineno):
                continue
            if not (target := _decorator(trees[path], cls, names)):
                continue
            module, name = target
            stem = path.rpartition("/")[0] + "/" + module
            sibling = stem + ".py"
            # Python resolves a sibling package before a same-named module.
            if sibling not in helpers or sibling == path or stem + "/__init__.py" in sources:
                continue
            if (sibling, name) not in checked:
                checked[sibling, name] = _installs(catalog, trees[sibling], sibling, name)
            if checked[sibling, name]:
                sites[cls.name] = (path, sibling)
    return sites

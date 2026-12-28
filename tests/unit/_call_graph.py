"""The calls a function can make, read from its source: each name and dotted name it reads,
resolved in its module, its closure and the imports inside it, and followed into every
function of `server` it names (a class it names, through each of its methods). A call
through a value the source cannot resolve, such as a client passed in, is not followed: a
scan finds what the code names, however many calls down, and a function that calls such a
value's method is told by the method's name (`calls_method`). `paths_to` reads the calls
forwards from where they start; `callers_of` reads them backwards from where they end,
through the few modules that name each step."""

from __future__ import annotations

import ast
import functools
import importlib
import inspect
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

Function = Callable[..., Any]
_Def = ast.FunctionDef | ast.AsyncFunctionDef


def name_of(fn: Function) -> str:
    return f"{fn.__module__}.{fn.__qualname__}"


@functools.cache
def _tree(filename: str) -> ast.Module:
    return ast.parse(Path(filename).read_text(encoding="utf-8"))


def _first_line(node: _Def) -> int:
    """The line a function's code starts on: its first decorator's."""
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


@functools.cache
def _outer_defs(filename: str) -> dict[int, _Def]:
    """The functions of a module that its names reach, by first line: those of the module
    body and of its classes, under a module-level `if` or `try` too."""
    defs: dict[int, _Def] = {}
    stack: list[ast.stmt] = list(_tree(filename).body)
    while stack:
        node = stack.pop()
        if isinstance(node, _Def):
            defs[_first_line(node)] = node
        elif isinstance(node, ast.ClassDef | ast.If | ast.Try):
            for part in ("body", "orelse", "finalbody"):
                stack.extend(getattr(node, part, []))
            for handler in getattr(node, "handlers", []):
                stack.extend(handler.body)
    return defs


@functools.cache
def _all_defs(filename: str) -> dict[int, _Def]:
    """Every function of a module, nested ones included, by first line."""
    return {_first_line(n): n for n in ast.walk(_tree(filename)) if isinstance(n, _Def)}


def _source(fn: Function) -> _Def | None:
    code = getattr(fn, "__code__", None)
    # A function made at run time (a dataclass's `__init__`) has no source file.
    if code is None or not Path(code.co_filename).is_file():
        return None
    line = code.co_firstlineno
    return _outer_defs(code.co_filename).get(line) or _all_defs(code.co_filename).get(line)


def _reads(node: _Def) -> tuple[list[tuple[str, ...]], dict[str, Any]]:
    """Each name and dotted name `node` reads, whole (`a.b.c`, not `a.b` again), and the
    names its imports of `server` modules bind."""
    chains: list[tuple[str, ...]] = []
    imported: dict[str, Any] = {}
    stack: list[ast.AST] = [node]
    while stack:
        at = stack.pop()
        if isinstance(at, ast.Name | ast.Attribute) and isinstance(at.ctx, ast.Load):
            attrs: list[str] = []
            base: ast.expr = at
            while isinstance(base, ast.Attribute):
                attrs.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name):
                chains.append((base.id, *reversed(attrs)))
            else:
                stack.append(base)  # `call().attr`: the call reads names too
        elif isinstance(at, ast.ImportFrom) and (at.module or "").startswith("server."):
            module = importlib.import_module(str(at.module))
            for alias in at.names:
                bound = alias.asname or alias.name
                if hasattr(module, alias.name):
                    imported[bound] = getattr(module, alias.name)
                else:
                    imported[bound] = importlib.import_module(f"{at.module}.{alias.name}")
        elif isinstance(at, ast.Import):
            for alias in at.names:
                if alias.name.startswith("server.") and alias.asname:
                    imported[alias.asname] = importlib.import_module(alias.name)
        else:
            stack.extend(ast.iter_child_nodes(at))
    return chains, imported


def _resolved(chain: tuple[str, ...], scope: Mapping[str, Any]) -> Any:
    """What a dotted name reads in `scope`; None when it cannot be told."""
    if chain[0] not in scope:
        return None
    value = scope[chain[0]]
    for attr in chain[1:]:
        try:
            value = getattr(value, attr)
        except Exception:  # noqa: BLE001 — a value the scan cannot read is one it does not follow
            return None
    return value


def _functions(value: Any) -> Iterator[Function]:
    """The functions of `server` that `value` names: itself, a bound method's function, or
    each method of a class."""
    if inspect.ismethod(value):
        value = value.__func__
    members = [value]
    if inspect.isclass(value) and value.__module__.startswith("server."):
        members = [getattr(m, "__func__", m) for m in list(vars(value).values())]
    for member in members:
        if inspect.isfunction(member) and member.__module__.startswith("server."):
            yield inspect.unwrap(member)


def _closure(fn: Function) -> dict[str, Any]:
    """The values of the names `fn` closes over that are bound."""
    out = {}
    for name, cell in zip(fn.__code__.co_freevars, fn.__closure__ or (), strict=True):
        try:
            out[name] = cell.cell_contents
        except ValueError:  # a cell not bound yet
            continue
    return out


@functools.cache
def callees(fn: Function) -> tuple[Function, ...]:
    """The functions of `server` that `fn`'s source names, in the order it names them."""
    node = _source(fn)
    if node is None:
        return ()
    chains, imported = _reads(node)
    scope = {**fn.__globals__, **_closure(fn), **imported}
    found = (callee for chain in chains for callee in _functions(_resolved(chain, scope)))
    return tuple(dict.fromkeys(found))


def calls_method(fn: Function, names: Collection[str]) -> bool:
    """Whether `fn`'s source calls a method by one of `names` on a value (`client.embed(...)`),
    a call the scan cannot follow when the value is passed in or made at run time."""
    node = _source(fn)
    return node is not None and any(
        isinstance(at, ast.Call) and isinstance(at.func, ast.Attribute) and at.func.attr in names
        for at in ast.walk(node)
    )


def paths_to(
    starts: Iterable[Function],
    targets: Collection[Function] | Callable[[Function], bool],
    *,
    skip: Collection[tuple[str, str]] = (),
) -> dict[Function, tuple[str, ...]]:
    """For each of `starts` that reaches one of `targets` (the functions, or a test of a
    function), itself included, a shortest chain of calls to one, each function by its
    qualified name, never through a (caller, callee) pair `skip` names. The graph is read
    once, for every start."""
    is_target = targets if callable(targets) else targets.__contains__
    starts = list(starts)
    skipped = {caller for caller, _ in skip}
    edges: dict[Function, list[Function]] = {}
    queue = deque(dict.fromkeys(inspect.unwrap(fn) for fn in starts))
    while queue:
        fn = queue.popleft()
        if fn in edges:
            continue
        found = callees(fn)
        if name_of(fn) in skipped:
            found = tuple(c for c in found if (name_of(fn), name_of(c)) not in skip)
        edges[fn] = list(found)
        queue.extend(c for c in found if c not in edges)
    # Backwards from the targets: each function's next call on a shortest chain to one.
    callers: dict[Function, list[Function]] = {}
    for fn, made in edges.items():
        for callee in made:
            callers.setdefault(callee, []).append(fn)
    hop: dict[Function, Function | None] = dict.fromkeys(fn for fn in edges if is_target(fn))
    back = deque(hop)
    while back:
        callee = back.popleft()
        for caller in callers.get(callee, ()):
            if caller not in hop:
                hop[caller] = callee
                back.append(caller)
    return {
        start: _chain(inspect.unwrap(start), hop)
        for start in starts
        if inspect.unwrap(start) in hop
    }


def _chain(at: Function | None, hop: Mapping[Function, Function | None]) -> tuple[str, ...]:
    """The chain of calls from `at` that `hop` holds, each function by its qualified name."""
    chain: list[str] = []
    while at is not None:
        chain.append(name_of(at))
        at = hop[at]
    return tuple(chain)


@functools.cache
def _server_sources() -> dict[str, str]:
    """The source of each module of `server` by its dotted name, but a `__main__`, which
    runs its command when imported."""
    root = Path(__file__).resolve().parents[2]
    sources = {}
    for path in sorted((root / "server").rglob("*.py")):
        module = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        if not module.endswith(".__main__"):
            sources[module] = path.read_text(encoding="utf-8")
    return sources


@functools.cache
def _defined_in(module: str) -> tuple[Function, ...]:
    """The functions a name of `module` reaches that the module defines: its functions
    and the methods of its classes."""
    values = list(vars(importlib.import_module(module)).values())
    found = (fn for value in values for fn in _functions(value))
    return tuple(dict.fromkeys(fn for fn in found if fn.__module__ == module))


def callers_of(
    targets: Iterable[Function], *, skip: Collection[tuple[str, str]] = ()
) -> dict[Function, tuple[str, ...]]:
    """Each function of `server` that reaches one of `targets`, itself included, with a
    shortest chain of calls to one, each function by its qualified name, never through a
    (caller, callee) pair `skip` names: the calls `paths_to` follows, read backwards from
    the targets. A function's callers are looked for in its own module and in each module
    whose source holds both a name the function is bound to, or its class, and the last
    name of the module that binds it: the import a caller needs. A module that binds it
    again (a package's re-export, an alias, an instance of its class) adds its name. One
    reached only through a field of another value, such as a hooks object, is not found,
    nor one reached through its module as another module binds it and a caller imports it
    from there (`from a import store_alias`, then `store_alias.fn()`): the caller's source
    need not name the function's module. It reads the few modules that name each step,
    where `paths_to` from many starts reads most of the server."""
    hop: dict[Function, Function | None] = dict.fromkeys(inspect.unwrap(fn) for fn in targets)
    # What callers are looked for by: a function, a name a module gives it or the class
    # that holds it, and that module.
    keys: deque[tuple[Function, str, str]] = deque(map(_home, hop))
    seen = set(keys)
    while keys:
        callee, name, home = keys.popleft()
        held = getattr(importlib.import_module(home), name, callee)
        leaf = home.rpartition(".")[2]
        for module, source in _server_sources().items():
            if module != home and not (name in source and leaf in source):
                continue
            for again, value in list(vars(importlib.import_module(module)).items()):
                key = (callee, again, module)
                if key not in seen and _holds(value, held):
                    seen.add(key)
                    keys.appendleft(key)  # as near the targets as `callee`
            for caller in _defined_in(module):
                if (
                    caller not in hop
                    and (name_of(caller), name_of(callee)) not in skip
                    and callee in callees(caller)
                ):
                    hop[caller] = callee
                    seen.add(_home(caller))
                    keys.append(_home(caller))
    return {fn: _chain(fn, hop) for fn in hop}


def _home(fn: Function) -> tuple[Function, str, str]:
    """`fn`, the name `fn`, or the class that holds it, has in the module that defines
    it, and that module."""
    return fn, fn.__qualname__.partition(".")[0], fn.__module__


def _holds(value: Any, held: Any) -> bool:
    """Whether `value` reaches what `held` does: it is `held`, or an instance of the class
    `held`."""
    return value is held or (inspect.isclass(held) and isinstance(value, held))

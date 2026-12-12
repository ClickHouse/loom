"""Which import bindings of a name are the rename target. An import's module resolves to
a repository file with the index's own import ladder run against the file's include
edges, and a binding is the target's when that file defines or re-exports the name:
the module set, grown to a fixpoint through re-exports and star imports. Pure.

Python is resolved here; TypeScript and JavaScript add their ladder to `_RESOLVERS`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from typing import Literal

from server.code.domain.extract.lang_python import (
    STUB_SCOPE,
    join_spec,
    module_scope,
    resolve_import_map,
)
from server.code.domain.rename.facts import FileFacts, Variable
from server.code.domain.rename.limits import MAX_FOLLOW, MODULE_ROUNDS

_IMPORT_KINDS = frozenset({"import", "import_alias", "from_import"})


@dataclass(frozen=True, slots=True)
class Resolved:
    kind: Literal["path", "external", "unbound"]  # unbound: should name a file, none matches
    path: str = ""


EXTERNAL = Resolved("external")  # a package, the standard library
UNBOUND = Resolved("unbound")


@dataclass(frozen=True, slots=True)
class ModuleSet:
    paths: frozenset[str]  # the files that define or re-export the name
    import_vars: frozenset[tuple[str, int]]  # (path, variable id): imports of the target
    reexports: frozenset[tuple[str, int]]  # (path, occ index): `export {X} from` of the target
    unbound_vars: frozenset[tuple[str, int]]  # imports whose module matches no indexed file
    follow: tuple[str, ...]  # indexed files to parse for the name and call again with


def module_name(path: str) -> str:
    """The module a Python file is to an import: `pkg/__init__.py` and `pkg.pyi` are `pkg`."""
    return module_scope(path).removesuffix(f".{STUB_SCOPE}").removesuffix(".__init__")


def names_module(path: str, dotted: str) -> bool:
    """Whether `dotted` names the module of `path`, whole or as its trailing part (a
    `src/` layout, or a root the index's ladder put on the path)."""
    mod = module_name(path)
    return bool(dotted) and (mod == dotted or mod.endswith(f".{dotted}"))


def _python(path: str, spec: str, present: frozenset[str]) -> Resolved:
    if hit := resolve_import_map(path, [spec], set(present)).get(spec):
        return Resolved("path", hit)
    # The include edges hold what the ingest resolved through roots the ladder above
    # does not know (a manifest's package root): one that names the module stands.
    found = [p for p in present if names_module(p, spec.lstrip("."))]
    if len(found) == 1:
        return Resolved("path", found[0])
    return UNBOUND if spec.startswith(".") else EXTERNAL


_RESOLVERS: dict[str, Callable[[str, str, frozenset[str]], Resolved]] = {"python": _python}


def resolve_spec(
    path: str, spec: str, grammar: str, includes: Mapping[str, frozenset[str]]
) -> Resolved:
    """The file a module specifier written in `path` names, against `path`'s includes."""
    return _RESOLVERS[grammar](path, spec, includes.get(path, frozenset()))


def import_specs(v: Variable, name: str, grammar: str) -> list[str]:
    """The specifiers an import of `name` may name the target by: Python's
    `from pkg import Foo` is `pkg`, or the submodule `pkg.Foo`."""
    if grammar == "python":
        return [v.module_spec, join_spec(v.module_spec, name)]
    return [v.module_spec]


def _imports(v: Variable, name: str) -> bool:
    """An import binding `name` by that name: not an alias of another, not a module."""
    return v.imported == name and not _IMPORT_KINDS.isdisjoint(v.kinds)


def _stub_twin(path: str) -> str:
    if path.endswith(".pyi"):
        return path[:-1]
    return f"{path}i" if path.endswith(".py") else ""


def module_set(
    name: str,
    def_paths: Set[str],
    facts: Mapping[str, FileFacts],
    includes: Mapping[str, frozenset[str]],
    followed: Set[str] = frozenset(),
) -> ModuleSet:
    """The files that define or re-export `name` (from `def_paths` and their stub twins),
    and the import bindings, in any scope, whose module is one of them. `facts` holds the
    parsed candidates and the files followed so far (`followed`, read or not); a binding
    whose file is not in `facts` asks for it in `follow`, up to MAX_FOLLOW files a plan,
    and is unbound past that."""
    paths = {p for d in def_paths for p in (d, _stub_twin(d)) if p}
    marked: set[tuple[str, int]] = set()
    reexports: set[tuple[str, int]] = set()
    for _ in range(MODULE_ROUNDS):
        size = len(paths), len(marked)
        for path, ff in sorted(facts.items()):
            if ff.status == "ok":
                _grow(name, path, ff, includes, paths, marked, reexports)
        if (len(paths), len(marked)) == size:
            break
    unbound, follow = _pending(name, facts, includes, paths, marked, followed)
    return ModuleSet(
        frozenset(paths), frozenset(marked), frozenset(reexports), frozenset(unbound), follow
    )


def _grow(
    name: str,
    path: str,
    ff: FileFacts,
    includes: Mapping[str, frozenset[str]],
    paths: set[str],
    marked: set[tuple[str, int]],
    reexports: set[tuple[str, int]],
) -> None:
    """One round over one file: mark its imports of the target, and add it to `paths`
    when it re-exports the target (a Python module-level import always does)."""

    def into(spec: str) -> bool:
        return resolve_spec(path, spec, ff.grammar, includes).path in paths

    for v in ff.variables:
        if (path, v.id) in marked or not _imports(v, name):
            continue
        if any(into(spec) for spec in import_specs(v, name, ff.grammar)):
            marked.add((path, v.id))
            exported = ff.grammar == "python" or any(
                o.role == "export_spec" and o.var == v.id for o in ff.occs
            )
            if v.scope == 0 and exported:
                paths.add(path)
    for i, o in enumerate(ff.occs):
        if o.role == "reexport_spec" and o.name == name and into(o.spec):
            reexports.add((path, i))
            paths.add(path)
    if any(into(spec) for spec in ff.star_specs):
        paths.add(path)


def _pending(
    name: str,
    facts: Mapping[str, FileFacts],
    includes: Mapping[str, frozenset[str]],
    paths: set[str],
    marked: set[tuple[str, int]],
    followed: Set[str],
) -> tuple[set[tuple[str, int]], tuple[str, ...]]:
    """(unbound import bindings, files to follow). A binding whose module resolves to a
    file not parsed yet waits for it; one that resolves to no file, to a file that was
    followed and not read, or to one past the follow cap is unbound. A star import's
    module is followed too: a chain of barrels re-exports through files without the
    name."""
    unbound: set[tuple[str, int]] = set()
    follow: dict[str, None] = {}

    def ask(p: str) -> bool:
        if p in follow or (p not in followed and len(followed) + len(follow) < MAX_FOLLOW):
            follow[p] = None
            return True
        return False

    later: list[str] = []
    for path, ff in sorted(facts.items()):
        if ff.status != "ok":
            continue
        for v in ff.variables:
            if (path, v.id) in marked or not _imports(v, name):
                continue
            found = [
                resolve_spec(path, s, ff.grammar, includes)
                for s in import_specs(v, name, ff.grammar)
            ]
            unread = [r.path for r in found if r.kind == "path" and r.path not in facts]
            if any(ask(p) for p in unread):
                continue
            if unread or found[0].kind == "unbound":
                unbound.add((path, v.id))
        if path not in paths:
            for spec in ff.star_specs:
                r = resolve_spec(path, spec, ff.grammar, includes)
                if r.kind == "path" and r.path not in facts:
                    later.append(r.path)
    for p in later:
        ask(p)
    return unbound, tuple(sorted(follow))

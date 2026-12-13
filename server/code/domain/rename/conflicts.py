"""Shadowing: where the new name would change what a name means once the plan's edits
apply. It reads the files that keep edits and the files a star import puts in the module
set, with the new name's own occurrences and bindings already in their facts, and the
index's definitions of the new name. A star import from outside the module set never
shadows an edit: `bind.certain` keeps every module-scope binding it may rebind out of
the diff, and the module set holds no file with one. Pure."""

from __future__ import annotations

from collections.abc import Mapping

from server.code.domain.rename.bind import Placement, Sites
from server.code.domain.rename.facts import (
    RESOLVED,
    FileFacts,
    Variable,
    chain,
    class_of,
    lookup_chain,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import ModuleSet

Bindings = Mapping[tuple[int, str], tuple[Variable, ...]]


def shadowing(
    sites: Sites,
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
    modules: ModuleSet,
) -> list[tuple[str, int]]:
    """(path, line) of every conflict, sorted, at most MAX_CONFLICTS: the new name
    already bound where the target binds (declared), bound between an edited reference
    and the target (capture), or read through the target's scope today (reverse
    capture: a rename to `len` would take over `len(...)`); in a file a star import puts
    in the module set, a binding or a free read of the new name, which the star import
    would then supply; for a member target, a member of that name in the owner's class
    family or in another base of one of its subclasses; and for a fixture target, a
    fixture of that name pytest may find instead (`_fixtures`). `modules` is the module
    set `bind` read."""
    out: set[tuple[str, int]] = set()
    for path, targets in sites.targets.items():
        ff = facts[path]
        bound = variables_by_scope(ff)
        for vid in targets:
            v = ff.variables[vid]
            out.update((path, line) for line in _declared(ff, bound, v, new))
            out.update((path, line) for line in _captured(ff, bound, v, new))
            out.update((path, line) for line in _reverse(ff, v, new))
    if place.scope == "module":
        for path in modules.star_paths:
            out.update((path, line) for line in _star_taken(facts[path], new))
    if place.scope == "member":
        out.update(_members(facts, ix, place, new, sites.mixins))
    if place.kind == "fixture" and not place.fixture_name:
        out.update(_fixtures(sites, ix))
    return sorted(out)[:MAX_CONFLICTS]


def _declared(ff: FileFacts, bound: Bindings, v: Variable, new: str) -> list[int]:
    return [ff.occs[w.decls[0]].line for w in bound.get((v.scope, new), ())]


def _captured(ff: FileFacts, bound: Bindings, v: Variable, new: str) -> list[int]:
    """An edited read of `v` that meets a binding of the new name before `v`'s scope."""
    out = []
    for r in ff.occs:
        if r.var != v.id or r.role not in RESOLVED:
            continue
        for s in lookup_chain(ff.scopes, r.scope):
            if s.id == v.scope:
                break
            if (s.id, new) in bound:
                out.append(r.line)
                break
    return out


def _reverse(ff: FileFacts, v: Variable, new: str) -> list[int]:
    """A read of the new name that would reach `v`'s scope first once `v` is renamed,
    through the binding it reads or another it may (`Occ.also`)."""
    out = []
    for q in ff.occs:
        if q.name != new or q.role not in RESOLVED:
            continue
        for var in (q.var, *q.also):
            today = ff.variables[var].scope if var >= 0 else -1
            hit = next(
                (s.id for s in lookup_chain(ff.scopes, q.scope) if s.id in (today, v.scope)), -1
            )
            if hit == v.scope != today:
                out.append(q.line)
    return out


def _star_taken(ff: FileFacts, new: str) -> list[int]:
    """In a file a star import will supply the new name to: a module-scope binding of the
    new name, which then decides what the file exports under it, and a free read of the
    new name, which the star import would answer."""
    out = [ff.occs[v.decls[0]].line for v in ff.variables if v.scope == 0 and v.name == new]
    out += [q.line for q in ff.occs if q.name == new and q.role in RESOLVED and q.var < 0]
    return out


def _members(
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
    mixins: frozenset[str],
) -> set[tuple[str, int]]:
    """A definition of the new name in the owner's class family, `self.new` in one of
    its classes, or a binding of the new name in the owner's body; and a definition or
    `self.new` in a class named like another base of a subclass (a mixin, `Sites.mixins`),
    which may come before the owner in the subclass's method order. A base the parse
    cannot name, of a subclass whose class the facts do not read, or of a subclass the
    family read did not reach ('') may be any class."""
    family = () if ix.family is None else (ix.family.owner, *ix.family.subclasses, *ix.family.bases)
    classes = {d.qualified_name for d in family}

    def mixin(cls: str) -> bool:
        return "" in mixins or cls in mixins

    out = {
        (d.path, d.start_line)
        for d in ix.new_name_defs
        if d.parent in classes or ("::" in d.parent and mixin(d.parent.rpartition("::")[2]))
    }
    lines = {(d.path, d.start_line, d.name) for d in family}
    for path, s in place.owner_scopes:
        ff = facts[path]
        out.update(
            (path, ff.occs[w.decls[0]].line) for w in ff.variables if w.scope == s and w.name == new
        )
    for path, ff in facts.items():
        for o in ff.occs:
            # `self.new` in a method, or in a def or lambda nested in it, whose receiver
            # may be the method's
            method = (
                next((s for s in chain(ff.scopes, o.scope) if s.receiver), None)
                if o.name == new and o.role == "member"
                else None
            )
            cls = class_of(ff, method) if method and method.receiver == o.receiver else None
            if cls is not None and (
                (path, cls.id) in place.owner_scopes
                or (path, cls.line, cls.owner) in lines
                or mixin(cls.owner)
            ):
                out.add((path, o.line))
    return out


def _fixtures(sites: Sites, ix: IndexFacts) -> set[tuple[str, int]]:
    """pytest finds a fixture by name in the requesting module, then in the conftest.py
    files on the way up from it. A fixture of the new name there may answer an edited
    request, or be answered by the renamed fixture in place of what it answers today:
    for a file that keeps edits, each such fixture is a conflict. So is the target's
    definition when a conftest.py above its file holds a fixture of the new name: the
    tests below the target that request that fixture today, which hold no old name for
    a plan to read, would get the target instead."""
    found = [d for d in ix.new_name_defs if d.kind == "fixture"]
    out = {
        (d.path, d.start_line)
        for path in sites.edits
        for d in found
        if d.path == path or _conftest_over(d.path, path)
    }
    head = ix.target[0]
    if any(d.path != head.path and _conftest_over(d.path, head.path) for d in found):
        out.add((head.path, head.start_line))
    return out


def _conftest_over(conftest: str, path: str) -> bool:
    """Whether `conftest` is a conftest.py in the directory of `path` or one above it."""
    folder, _, name = conftest.rpartition("/")
    return name == "conftest.py" and (not folder or path.startswith(f"{folder}/"))

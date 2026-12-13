"""Shadowing: where the new name would change what a name means once the plan's edits
apply. It reads the files that keep edits, the files a star import puts in the module
set, and the modules their other star imports name, with the new name's own
occurrences and bindings already in their facts. Pure."""

from __future__ import annotations

from collections.abc import Mapping

from server.code.domain.rename.bind import Placement, Sites, foreign_bases
from server.code.domain.rename.facts import (
    RESOLVED,
    FileFacts,
    Variable,
    class_of,
    lookup_chain,
    method_of,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import ModuleSet, Resolver, may_export

Bindings = Mapping[tuple[int, str], tuple[Variable, ...]]


def shadowing(
    sites: Sites,
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
    modules: ModuleSet,
    resolve: Resolver,
) -> list[tuple[str, int]]:
    """(path, line) of every conflict, sorted, at most MAX_CONFLICTS: the new name
    already bound where the target binds (declared), bound between an edited reference
    and the target (capture), or read through the target's scope today (reverse
    capture: a rename to `len` would take over `len(...)`); the same in a file a star
    import supplies the target to; in such a file, and in one where the plan renames a
    module-scope variable, a star import that may supply the new name from a module
    outside the set, since a later star import rebinds it; and for a member target, a
    member of that name in the owner's class family or in another base of one of its
    subclasses. `modules` is the module set `bind` read, and `resolve` the resolver it
    was built with."""
    out: set[tuple[str, int]] = set()
    module_level: set[str] = set()  # files where a module-scope variable is renamed
    for path, targets in sites.targets.items():
        ff = facts[path]
        bound = variables_by_scope(ff)
        for vid in targets:
            v = ff.variables[vid]
            out.update((path, line) for line in _declared(ff, bound, v, new))
            out.update((path, line) for line in _captured(ff, bound, v, new))
            out.update((path, line) for line in _reverse(ff, v, new))
            if v.scope == 0:
                module_level.add(path)
    for path, reads in sites.star_reads.items():
        out.update((path, line) for line in _star_captured(facts[path], reads, new))
    star_files = set(sites.star_reads)
    if place.scope == "module":
        star_files |= modules.star_paths
    for path in star_files:
        out.update((path, line) for line in _star_taken(facts[path], new))
    for path in star_files | module_level:
        out.update((path, line) for line in _star_rivals(path, facts, new, modules, resolve))
    if place.scope == "member":
        out.update(_members(facts, ix, place, new))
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
    """A read of the new name that would reach `v`'s scope first once `v` is renamed."""
    out = []
    for q in ff.occs:
        if q.name != new or q.role not in RESOLVED:
            continue
        today = ff.variables[q.var].scope if q.var >= 0 else -1
        for s in lookup_chain(ff.scopes, q.scope):
            if s.id == today:
                break
            if s.id == v.scope:
                out.append(q.line)
                break
    return out


def _star_captured(ff: FileFacts, reads: tuple[int, ...], new: str) -> list[int]:
    """A renamed read a star import supplies that meets a binding of the new name on its
    way to the module, which would answer it first."""
    bound = variables_by_scope(ff)
    return [
        r.line
        for r in (ff.occs[i] for i in reads)
        if any((s.id, new) in bound for s in lookup_chain(ff.scopes, r.scope))
    ]


def _star_taken(ff: FileFacts, new: str) -> list[int]:
    """In a file a star import will supply the new name to: a module-scope binding of the
    new name, which then decides what the file exports under it, and a free read of the
    new name, which the star import would answer."""
    out = [ff.occs[v.decls[0]].line for v in ff.variables if v.scope == 0 and v.name == new]
    out += [q.line for q in ff.occs if q.name == new and q.role in RESOLVED and q.var < 0]
    return out


def _star_rivals(
    path: str, facts: Mapping[str, FileFacts], new: str, modules: ModuleSet, resolve: Resolver
) -> list[int]:
    """The lines of the star imports in `path` that may supply the new name from a module
    outside the set (`may_export`): which binding of the name the file reads and exports
    then depends on the statements' order, since a later star import rebinds it."""
    ff = facts[path]
    return [
        line
        for spec, line in zip(ff.star_specs, ff.star_lines, strict=True)
        if (r := resolve(path, spec, ff.grammar)).path not in modules.paths
        and may_export(new, r, facts)
    ]


def _members(
    facts: Mapping[str, FileFacts], ix: IndexFacts, place: Placement, new: str
) -> set[tuple[str, int]]:
    """A definition of the new name in the owner's class family, `self.new` in one of
    its classes, or a binding of the new name in the owner's body; and a definition or
    `self.new` in a class named like another base of a subclass (a mixin), which may
    come before the owner in the subclass's method order (`bind.foreign_bases`). A base
    the parse cannot name, or of a subclass whose class the facts do not read, may be
    any class."""
    family = () if ix.family is None else (ix.family.owner, *ix.family.subclasses, *ix.family.bases)
    classes = {d.qualified_name for d in family}
    mixins = {b for bases in foreign_bases(ix, facts).values() for b in bases}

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
            method = method_of(ff, o) if o.name == new and o.role == "member" else None
            cls = class_of(ff, method) if method is not None else None
            if cls is not None and (
                (path, cls.id) in place.owner_scopes
                or (path, cls.line, cls.owner) in lines
                or mixin(cls.owner)
            ):
                out.add((path, o.line))
    return out

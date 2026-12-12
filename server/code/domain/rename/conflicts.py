"""Shadowing: where the new name would change what a name means once the plan's edits
apply. It reads the files that keep edits, with the new name's own occurrences and
bindings already in their facts. Pure."""

from __future__ import annotations

from collections.abc import Mapping

from server.code.domain.rename.bind import Placement, Sites
from server.code.domain.rename.facts import (
    RESOLVED,
    FileFacts,
    Variable,
    chain,
    method_of,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS

Bindings = Mapping[tuple[int, str], tuple[Variable, ...]]


def shadowing(
    sites: Sites,
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
) -> list[tuple[str, int]]:
    """(path, line) of every conflict, sorted, at most MAX_CONFLICTS: the new name
    already bound where the target binds (declared), bound between an edited reference
    and the target (capture), or read through the target's scope today (reverse
    capture: a rename to `len` would take over `len(...)`); and for a member target,
    a member of that name in the owner's class family."""
    out: set[tuple[str, int]] = set()
    for path, targets in sites.targets.items():
        ff = facts[path]
        bound = variables_by_scope(ff)
        for vid in targets:
            v = ff.variables[vid]
            out.update((path, line) for line in _declared(ff, bound, v, new))
            out.update((path, line) for line in _captured(ff, bound, v, new))
            out.update((path, line) for line in _reverse(ff, v, new))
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
        for k, s in enumerate(chain(ff.scopes, r.scope)):
            if s.id == v.scope:
                break
            if not (k and s.kind == "class") and (s.id, new) in bound:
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
        for k, s in enumerate(chain(ff.scopes, q.scope)):
            if s.id == today:
                break
            if s.id == v.scope and not (k and s.kind == "class"):
                out.append(q.line)
                break
    return out


def _members(
    facts: Mapping[str, FileFacts], ix: IndexFacts, place: Placement, new: str
) -> set[tuple[str, int]]:
    """A definition of the new name in the owner's class family, `self.new` in one of
    its classes, or a binding of the new name in the owner's body."""
    family = () if ix.family is None else (ix.family.owner, *ix.family.subclasses, *ix.family.bases)
    classes = {d.qualified_name for d in family}
    out = {(d.path, d.start_line) for d in ix.new_name_defs if d.parent in classes}
    lines = {(d.path, d.start_line, d.name) for d in family}
    for path, ff in facts.items():
        bound = variables_by_scope(ff)
        out.update(
            (path, ff.occs[w.decls[0]].line)
            for p, s in place.owner_scopes
            if p == path
            for w in bound.get((s, new), ())
        )
        for o in ff.occs:
            method = method_of(ff, o) if o.name == new and o.role == "member" else None
            cls = ff.scopes[method.parent] if method is not None else None
            if cls is not None and (
                (path, cls.id) in place.owner_scopes or (path, cls.line, cls.owner) in lines
            ):
                out.add((path, o.line))
    return out

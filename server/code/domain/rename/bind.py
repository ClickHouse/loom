"""Pass B of a rename plan: each occurrence of the old name in the parsed files becomes
an edit, an unresolved site with its cause, a mention, or nothing (a use of another
definition of the name). Placement finds the target's declaration tokens first. The
parse decides; the index's edges cross-check a module target's bindings and decide a
member's only where the parse cannot type its receiver. Pure.

A member target's facts must hold its owner's name among their names, so `Owner.old`
and `x = Owner()` resolve to the owner's class.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from server.code.domain.extract.lang_python import join_spec
from server.code.domain.rename.causes import ATOMIC_CAUSES
from server.code.domain.rename.facts import (
    RECEIVER_WORDS,
    RESOLVED,
    FileFacts,
    Occ,
    Scope,
    Variable,
    VarKind,
    chain,
    method_of,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import CALL_EDGE_KINDS, Def, IndexFacts, strong
from server.code.domain.rename.modules import ModuleSet, names_module, resolve_spec
from server.code.domain.rename.plan import Edit

TargetScope = Literal["module", "member", "nested"]

# The variable kinds that can declare a target of each index kind.
_FUNCTION: frozenset[VarKind] = frozenset({"def", "member"})
_VALUE: frozenset[VarKind] = frozenset({"const", "let", "var", "assign"})
DECL_KINDS: dict[str, frozenset[VarKind]] = {
    **dict.fromkeys(("function", "method", "fixture", "test"), _FUNCTION),
    "class": frozenset({"class"}),
    "interface": frozenset({"interface"}),
    "enum": frozenset({"enum", "class"}),
    "type": frozenset({"type", "interface", "assign"}),
    **dict.fromkeys(("const", "variable", "constant"), _VALUE),
    **dict.fromkeys(("field", "property"), _VALUE | _FUNCTION),
}
_FIELD_KINDS = frozenset({"field", "variable", "property", "constant"})
# Calls that read a name from a string: the string is the name, not a mention of it.
_NAME_LOOKUPS = frozenset(
    {"getattr", "hasattr", "setattr", "delattr", "import_module", "__import__", "getfixturevalue"}
)
_SUBSCRIPT_LOOKUPS = frozenset({"globals", "vars", "locals", "__dict__"})
_ATTR_LOOKUPS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
# Bases every class may have that define no member a rename could collide with.
BASE_ALLOWLIST = frozenset(
    {"object", "ABC", "abc.ABC", "Generic", "typing.Generic", "Protocol", "typing.Protocol"}
)
_BUILTIN_TYPES = frozenset(
    {"str", "bytes", "int", "float", "bool", "list", "dict", "set", "frozenset", "tuple", "object"}
)
_MENTION_ROLES = frozenset({"string", "comment", "jsx_text", "text"})
# Every string or comment: a mention for a member or nested target, never a reference.
_TEXT_ROLES = _MENTION_ROLES | {
    "string_exact",
    "string_dotted",
    "string_annotation",
    "all_entry",
    "fixture_mark",
}
_FIXTURE_EDGE = 0.8  # own module or a conftest on the way up: pytest's nearest fixture
_WEAK_EDGE = 0.6  # a fixture of that name found only repo-wide
_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")
_TARGET_SCOPE: dict[str, TargetScope] = {"module": "module", "class": "member", "object": "member"}
_IMPORT_KINDS = frozenset({"import", "import_alias", "from_import"})
_DOTTED = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")

EDIT, SITE, MENTION, OTHER = "edit", "site", "mention", "other"
# What one occurrence becomes: (EDIT, replacement), (SITE, cause), (MENTION, ""), (OTHER, "").
Verdict = tuple[str, str]
_OTHER: Verdict = (OTHER, "")
_MENTION: Verdict = (MENTION, "")


@dataclass(frozen=True, slots=True)
class Placement:
    """Where the target is declared, as its definition files' facts read."""

    scope: TargetScope
    old: str
    kind: str  # the index's kind of the target
    owner: str  # a member target's class; '' otherwise
    decls: frozenset[tuple[str, int]]  # (path, occ index) of the declaration tokens
    variables: frozenset[tuple[str, int]]  # (path, variable id) the declarations bind
    owner_scopes: frozenset[tuple[str, int]]  # member: (path, scope id) of the owner's body
    owner_vars: frozenset[tuple[str, int]]  # member: (path, variable id) of the owner's name
    fixture_name: str  # a fixture declared with `name=`: the name its requests use


@dataclass(slots=True)
class Sites:
    edits: dict[str, list[Edit]] = field(default_factory=dict)  # path -> edits by position
    unresolved: list[tuple[str, int, str]] = field(default_factory=list)  # (path, line, cause)
    mentions: list[tuple[str, int]] = field(default_factory=list)
    # path -> the target variables of a file that keeps its edits
    targets: dict[str, frozenset[int]] = field(default_factory=dict)


def _owners(ff: FileFacts, scope: int) -> list[str]:
    """The names of the classes and functions around `scope`, outermost first."""
    return [s.owner for s in reversed(chain(ff.scopes, scope)) if s.owner]


def _target_scope(ff: FileFacts, scope: int) -> TargetScope:
    kind = next(s.kind for s in chain(ff.scopes, scope) if s.kind != "block")
    return _TARGET_SCOPE.get(kind, "nested")


def place(ix: IndexFacts, facts: Mapping[str, FileFacts]) -> Placement | None:
    """The target's declaration tokens in its definition files: declarations of the old
    name whose enclosing classes and functions are its qualified name's, and whose kind
    fits the index's. A Python instance attribute is declared by `self.x = ...` on its
    row's line. None when no token is found (`definition_not_placed`)."""
    head = ix.target[0]
    owners = head.qualified_name.split("::")[1:-1]
    fits = DECL_KINDS.get(head.kind, frozenset())
    decls, variables, scopes = set(), set(), set()
    for d in ix.target:
        ff = facts.get(d.path)
        if ff is None or ff.status != "ok":
            continue
        for i, o in enumerate(ff.occs):
            if o.role == "decl" and o.name == head.name:
                v = ff.variables[o.var]
                if _owners(ff, v.scope) == owners and fits.intersection(v.kinds):
                    decls.add((d.path, i))
                    variables.add((d.path, v.id))
                    scopes.add((d.path, v.scope))
            elif o.role == "member" and o.name == head.name and o.line == d.start_line:
                method = method_of(ff, o)
                if method is not None and _owners(ff, method.parent) == owners:
                    decls.add((d.path, i))
                    scopes.add((d.path, method.parent))
    if not decls:
        return None
    path, scope = min(scopes)
    target_scope = _target_scope(facts[path], scope)
    member = target_scope == "member"
    named = (facts[p].variables[v].fixture_name for p, v in variables)
    return Placement(
        scope=target_scope,
        old=head.name,
        kind=head.kind,
        owner=owners[-1] if member else "",
        decls=frozenset(decls),
        variables=frozenset(variables),
        owner_scopes=frozenset(scopes) if member else frozenset(),
        owner_vars=frozenset(_owner_vars(facts, scopes)) if member else frozenset(),
        fixture_name=next((n for n in named if n), ""),
    )


def _owner_vars(
    facts: Mapping[str, FileFacts], scopes: set[tuple[str, int]]
) -> set[tuple[str, int]]:
    out = set()
    for path, s in scopes:
        ff = facts[path]
        if (decl := ff.scopes[s].owner_decl) >= 0:
            out.add((path, ff.occs[decl].var))
    return out


@dataclass(slots=True)
class _Plan:
    """What every file's classification reads, computed once."""

    place: Placement
    ix: IndexFacts
    modules: ModuleSet
    new: str
    target_ids: frozenset[str]
    other_ids: frozenset[str]
    definers: frozenset[str]  # files of other definitions of the old name
    family: dict[tuple[str, int, str], Def]  # (path, line, name) -> owner and subclasses
    overrides: bool  # the family defines the member elsewhere too
    other_owners: frozenset[str]  # classes outside the family that define the old name


@dataclass(slots=True)
class _File:
    plan: _Plan
    path: str
    ff: FileFacts
    targets: frozenset[int]  # target variables here
    owner_vars: frozenset[int]  # a member target's owner class, bound or imported here
    unbound: frozenset[int]
    by_scope: dict[tuple[int, str], tuple[Variable, ...]]

    def module_var(self, name: str) -> Variable | None:
        found = self.by_scope.get((0, name), ())
        return found[0] if found else None


def bind(
    place: Placement,
    ix: IndexFacts,
    facts: Mapping[str, FileFacts],
    states: Mapping[str, str],
    modules: ModuleSet,
    new: str,
) -> Sites:
    """Every occurrence of the old name in `facts` as an edit, an unresolved site or a
    mention. `states` names the files that are `changed` locally or `index_stale`; any
    other file is current. `modules` is the module set of the old name for a module
    target and of the owner for a member target."""
    family = (ix.family.owner, *ix.family.subclasses) if ix.family is not None else ()
    names = {d.name for d in family}
    plan = _Plan(
        place=place,
        ix=ix,
        modules=modules,
        new=new,
        target_ids=ix.target_ids(),
        other_ids=ix.other_ids(),
        definers=frozenset(d.path for d in ix.same_name) - modules.paths,
        family={(d.path, d.start_line, d.name): d for d in family},
        overrides=ix.family is not None and bool(ix.family.overriders or ix.family.overridden),
        other_owners=frozenset(d.parent.rpartition("::")[2] for d in ix.same_name) - names,
    )
    member = place.scope == "member"
    targets = place.variables if member else place.variables | modules.import_vars
    owners = place.owner_vars | modules.import_vars if member else frozenset()
    sites = Sites()
    def_paths = {p for p, _ in place.decls}
    for path, ff in sorted(facts.items()):
        if ff.status != "ok":
            cause = "file_too_large" if ff.status == "too_large" else ff.status
            sites.unresolved.append((path, 0, cause))
            continue
        f = _File(
            plan,
            path,
            ff,
            frozenset(v for p, v in targets if p == path),
            frozenset(v for p, v in owners if p == path),
            frozenset(v for p, v in modules.unbound_vars if p == path),
            variables_by_scope(ff),
        )
        mentions_only = place.scope == "nested" and path not in def_paths
        _bind_file(f, states.get(path, ""), sites, mentions_only=mentions_only)
    sites.unresolved.extend(_family_sites(ix))
    sites.unresolved = sorted(set(sites.unresolved))
    sites.mentions = sorted(set(sites.mentions))
    return sites


def _family_sites(ix: IndexFacts) -> list[tuple[str, int, str]]:
    if ix.family is None:
        return []
    out = [
        (d.path, d.start_line, "override_family")
        for d in (*ix.family.overriders, *ix.family.overridden)
    ]
    if set(ix.family.external_bases) - BASE_ALLOWLIST:
        out.append((ix.target[0].path, ix.target[0].start_line, "external_base"))
    return out


def _bind_file(f: _File, state: str, sites: Sites, *, mentions_only: bool) -> None:
    """One file's occurrences, then its state and atomicity: a file with an atomic site
    keeps none of its edits, since a partly renamed file neither parses nor resolves."""
    p, ff = f.plan, f.ff
    classify = _CLASSIFIERS[p.place.scope]
    edits: list[Edit] = []
    unresolved: list[tuple[str, int, str]] = []
    atomic = False
    file_cause = (
        "changed_since_index"
        if state == "changed"
        else "index_stale_file"
        if state == "index_stale"
        else "parse_failed"
        if ff.has_error
        else None
    )
    for i, o in enumerate(ff.occs):
        if o.name != p.place.old:
            continue
        what, text = classify(f, i, o)
        if mentions_only and what != MENTION:
            continue
        if what == EDIT and file_cause:
            what, text = SITE, file_cause
        if what == EDIT:
            edits.append((o.line, o.col, o.end_col, text))
        elif what == SITE:
            unresolved.append((f.path, o.line, text))
            on_target = o.var in f.targets
            atomic |= text in ATOMIC_CAUSES and (text != "ambiguous_binding" or on_target)
        elif what == MENTION:
            sites.mentions.append((f.path, o.line))
    if atomic:
        unresolved += [(f.path, line, "file_not_edited") for line, *_ in edits]
        edits = []
    sites.unresolved.extend(unresolved)
    if edits:
        sites.edits[f.path] = sorted(edits)
        sites.targets[f.path] = f.targets


# ---------------------------------------------------------------------------- module targets


def _module(f: _File, i: int, o: Occ) -> Verdict:
    got = _MODULE_ROLES.get(o.role, _by_mention)(f, i, o)
    if got[0] == EDIT:
        return _flagged(f, o) or _cross_checked(f, o) or got
    if got == _OTHER and o.call and _compiler_edge_into_target(f, o):
        return SITE, "ambiguous_binding"
    return got


def _by_mention(f: _File, i: int, o: Occ) -> Verdict:
    return _MENTION if o.role in _MENTION_ROLES else _OTHER


def _bound(f: _File, i: int, o: Occ) -> Verdict:
    """A declaration or a read of a variable: the target's, an unbound import's, or
    a free name a star import may supply."""
    p = f.plan
    if (f.path, i) in p.place.decls or o.var in f.targets:
        return EDIT, f"{o.name}: {p.new}" if o.role == "shorthand" else p.new
    if p.place.kind == "fixture" and o.var >= 0 and "param" in f.ff.variables[o.var].kinds:
        return _fixture_request(f, f.ff.variables[o.var])
    if o.var in f.unbound:
        return SITE, "unbound_import"
    return _star(f) if o.var < 0 and o.role in RESOLVED else _OTHER


def _star(f: _File) -> Verdict:
    """A free name in a file with star imports: the target's when exactly one of them
    reaches the module set and none reaches an unknown module or another definer."""
    specs = f.ff.star_specs
    found = [resolve_spec(f.path, s, f.ff.grammar, f.plan.ix.includes) for s in specs]
    paths = f.plan.modules.paths
    into = sum(r.path in paths for r in found)
    unknown = any(r.kind != "path" or r.path in f.plan.definers for r in found)
    if into == 1 and not unknown:
        return EDIT, f.plan.new
    return (SITE, "star_import") if specs else _OTHER


def _import_spec(f: _File, i: int, o: Occ) -> Verdict:
    resolved = resolve_spec(f.path, o.spec, f.ff.grammar, f.plan.ix.includes) if o.spec else None
    return (EDIT, f.plan.new) if resolved and resolved.path in f.plan.modules.paths else _OTHER


def _reexport(f: _File, i: int, o: Occ) -> Verdict:
    return (EDIT, f.plan.new) if (f.path, i) in f.plan.modules.reexports else _OTHER


def _receiver_spec(v: Variable, receiver: str) -> str:
    """The module a dotted receiver names through its root's import: `pm.sub` with
    `import pkg.models as pm` is `pkg.models.sub`; '' when it is no module path."""
    root, _, rest = receiver.partition(".")
    if root != v.name or _IMPORT_KINDS.isdisjoint(v.kinds) or not _DOTTED.fullmatch(receiver):
        return ""
    if "import" in v.kinds:  # `import a.b` binds `a`, and `a.b` is reachable through it
        return receiver
    head = join_spec(v.module_spec, v.imported) if v.imported else v.module_spec
    return f"{head}.{rest}" if rest else head


def _module_member(f: _File, i: int, o: Occ) -> Verdict:
    """`pm.Foo`: the target's when the receiver is an import of a module in the set."""
    if o.receiver_var < 0:
        return _OTHER
    v = f.ff.variables[o.receiver_var]
    if v.dynamic_module:
        return SITE, "dynamic_dispatch"
    spec = _receiver_spec(v, o.receiver)
    resolved = resolve_spec(f.path, spec, f.ff.grammar, f.plan.ix.includes) if spec else None
    return (EDIT, f.plan.new) if resolved and resolved.path in f.plan.modules.paths else _OTHER


def _all_entry(f: _File, i: int, o: Occ) -> Verdict:
    return (EDIT, f.plan.new) if f.path in f.plan.modules.paths else _OTHER


def _dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Foo"` (a `mock.patch` target) names the module it is defined in."""
    named = any(names_module(p, o.spec) for p in f.plan.modules.paths)
    return (EDIT, f.plan.new) if named else _MENTION


def _annotation(f: _File, i: int, o: Occ) -> Verdict:
    """A string annotation: the exact name of the target is renamed inside its quotes;
    within a larger annotation it is left to the agent."""
    v = f.module_var(o.name)
    if v is not None and v.id not in f.targets:
        return _OTHER
    if v is not None and o.spec == o.name:
        return EDIT, f.plan.new
    return SITE, "annotation_string"


def _lookup(lookups: frozenset[str]) -> Callable[[_File, int, Occ], Verdict]:
    def rule(f: _File, i: int, o: Occ) -> Verdict:
        call = o.call_name.rsplit(".", 1)[-1]
        return (SITE, "name_in_string") if call in lookups else _MENTION

    return rule


def _fixture_mark(f: _File, i: int, o: Occ) -> Verdict:
    plain = f.plan.place.kind == "fixture" and not f.plan.place.fixture_name
    return (EDIT, f.plan.new) if plain else _MENTION


_MODULE_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    **dict.fromkeys(("decl", "ref", "type_ref", "export_spec", "shorthand"), _bound),
    "import_spec": _import_spec,
    "reexport_spec": _reexport,
    "member": _module_member,
    "all_entry": _all_entry,
    "string_dotted": _dotted,
    "string_annotation": _annotation,
    "string_exact": _lookup(_NAME_LOOKUPS | _SUBSCRIPT_LOOKUPS),
    "fixture_mark": _fixture_mark,
    "commonjs": lambda f, i, o: (SITE, "commonjs_module"),
}


def _flagged(f: _File, o: Occ) -> Verdict | None:
    """An edit through a name both a type and a value declare, or through a scope a
    `with` or a direct `eval` makes dynamic, is left to the agent."""
    ff = f.ff
    var = ff.variables[o.var] if o.var >= 0 else None
    if var is not None:
        same = f.by_scope.get((var.scope, var.name), ())
        if any(w.type_only for w in same) and any(w.value_only for w in same):
            return SITE, "rebound_name"
    for s in chain(ff.scopes, o.scope):
        if s.dynamic:
            return SITE, "dynamic_scope"
        if var is not None and s.id == var.scope:
            break
    return None


def _cross_checked(f: _File, o: Occ) -> Verdict | None:
    """An edit on a line the index binds strongly to another definition of the name,
    and not to the target, is ambiguous."""
    p = f.plan
    hits = [
        e for e in p.ix.edges_at.get((f.path, o.line), ()) if strong(e, f.path, p.ix.scip_stale)
    ]
    other = any(e.to_id in p.other_ids for e in hits)
    if other and not any(e.to_id in p.target_ids for e in hits):
        return SITE, "ambiguous_binding"
    return None


def _compiler_edge_into_target(f: _File, o: Occ) -> bool:
    p = f.plan
    if f.path in p.ix.scip_stale:
        return False
    hits = p.ix.edges_at.get((f.path, o.line), ())
    return any(e.tier == "scip" and e.to_id in p.target_ids for e in hits)


# ---------------------------------------------------------------------------- fixtures


def _fixture_request(f: _File, param: Variable) -> Verdict:
    """A parameter named like a fixture target is a request of it when the index binds
    its function to the target: from its own module or a conftest on the way up, it is
    renamed with its uses; found only repo-wide, or in a test with no edge, it is left
    to check. A fixture declared with `name=` is requested by that name instead."""
    p = f.plan
    if p.place.fixture_name:
        return _OTHER
    line = f.ff.scopes[param.scope].line
    hits = p.ix.edges_at.get((f.path, line), ())
    best = max(
        (e.confidence for e in hits if e.kind == "fixture_use" and e.to_id in p.target_ids),
        default=-1.0,
    )
    if best >= _FIXTURE_EDGE:
        return EDIT, p.new
    owner = f.ff.scopes[param.scope].owner
    if best >= _WEAK_EDGE or (best < 0 and (owner.startswith("test") or _TEST_PATH.search(f.path))):
        return SITE, "weak_binding"
    return _OTHER


# ---------------------------------------------------------------------------- member targets


def _member_target(f: _File, i: int, o: Occ) -> Verdict:
    p = f.plan
    if (f.path, i) in p.place.decls or (o.var >= 0 and o.var in f.targets):
        return EDIT, p.new
    if p.place.kind == "fixture" and o.var >= 0 and "param" in f.ff.variables[o.var].kinds:
        return _fixture_request(f, f.ff.variables[o.var])
    rule = _MEMBER_ROLES.get(o.role)
    if rule is not None:
        return rule(f, i, o)
    return _MENTION if o.role in _TEXT_ROLES else _OTHER


def _in_family(f: _File, cls: Scope) -> bool:
    return (f.path, cls.id) in f.plan.place.owner_scopes or (
        (f.path, cls.line, cls.owner) in f.plan.family
    )


def _member_access(f: _File, i: int, o: Occ) -> Verdict:
    """`self.old`, `super().old`, `Owner.old`, `x.old` with `x = Owner()`; then the
    index's call edges on the line; else the receiver's type is unknown."""
    p = f.plan
    method = method_of(f.ff, o) if o.receiver in RECEIVER_WORDS else None
    if method is not None:
        if not _in_family(f, f.ff.scopes[method.parent]):
            return _OTHER
        return (SITE, "override_family") if p.overrides else (EDIT, p.new)
    if o.receiver in ("super()", "super"):
        method = next((s for s in chain(f.ff.scopes, o.scope) if s.receiver), None)
        cls = f.ff.scopes[method.parent] if method is not None else None
        bases = cls.bases if cls is not None and _in_family(f, cls) else ()
        if any(b.rpartition(".")[2] == p.place.owner for b in bases):
            return EDIT, p.new
    typed = _typed(f, o)
    return typed if typed is not None else _by_edges(f, o)


def _names_owner(f: _File, v: Variable, dotted: str) -> bool:
    """Whether `dotted`, read through the variable `v` of its root, is the owner class:
    the owner's own name, or `mod.Owner` with `mod` an import of the owner's module."""
    if dotted == v.name:
        return v.id in f.owner_vars
    head, _, last = dotted.rpartition(".")
    spec = _receiver_spec(v, head) if last == f.plan.place.owner else ""
    resolved = resolve_spec(f.path, spec, f.ff.grammar, f.plan.ix.includes) if spec else None
    return resolved is not None and resolved.path in f.plan.modules.paths


def _typed(f: _File, o: Occ) -> Verdict | None:
    """The receiver's class when the parse knows it: the owner (an edit), a builtin or
    another class that defines the name (no use of the target), or None."""
    if o.receiver_var < 0:
        return None
    v = f.ff.variables[o.receiver_var]
    if _names_owner(f, v, o.receiver):
        return EDIT, f.plan.new
    if o.receiver != v.name or not v.value_type:
        return None
    vt = v.value_type
    if vt in _BUILTIN_TYPES or vt.rpartition(".")[2] in f.plan.other_owners:
        return _OTHER
    root = vt.partition(".")[0]
    for k, s in enumerate(chain(f.ff.scopes, v.scope)):
        found = f.by_scope.get((s.id, root), ()) if not (k and s.kind == "class") else ()
        if found:
            return (EDIT, f.plan.new) if _names_owner(f, found[0], vt) else None
    return None


def _by_edges(f: _File, o: Occ) -> Verdict:
    p = f.plan
    hits = [e for e in p.ix.edges_at.get((f.path, o.line), ()) if e.kind in CALL_EDGE_KINDS]
    sure = [e for e in hits if strong(e, f.path, p.ix.scip_stale)]
    into_target = any(e.to_id in p.target_ids for e in sure)
    if into_target and any(e.to_id in p.other_ids for e in sure):
        return SITE, "ambiguous_binding"
    alone = (
        sum(x.role == "member" and x.name == o.name and x.line == o.line for x in f.ff.occs) == 1
    )
    if into_target and alone:
        return EDIT, p.new
    if any(e.to_id in p.other_ids for e in sure):
        return _OTHER
    if any(e.to_id in p.target_ids for e in hits) and not into_target:
        return SITE, "weak_binding"
    return SITE, "dynamic_dispatch"


def _structural(f: _File, i: int, o: Occ) -> Verdict:
    owner = f.plan.ix.family.owner.kind if f.plan.ix.family is not None else ""
    return (SITE, "structural_member") if owner in ("interface", "type") else _OTHER


def _keyword(f: _File, i: int, o: Occ) -> Verdict:
    field_target = f.plan.place.kind in _FIELD_KINDS and f.ff.grammar == "python"
    return (SITE, "keyword_argument") if field_target else _OTHER


def _member_dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Owner.old"` names the member through its class's module."""
    module, _, cls = o.spec.rpartition(".")
    named = cls == f.plan.place.owner and any(names_module(p, module) for p in f.plan.modules.paths)
    return (EDIT, f.plan.new) if named else _MENTION


_MEMBER_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    "member": _member_access,
    "key": _structural,
    "kwarg": _keyword,
    "string_exact": _lookup(_ATTR_LOOKUPS),
    "string_dotted": _member_dotted,
}


# ---------------------------------------------------------------------------- nested targets


def _nested(f: _File, i: int, o: Occ) -> Verdict:
    """A definition inside a function: only its own file can name it."""
    if (f.path, i) in f.plan.place.decls or (o.var >= 0 and o.var in f.targets):
        return _flagged(f, o) or (EDIT, f.plan.new)
    return _MENTION if o.role in _TEXT_ROLES else _OTHER


_CLASSIFIERS: dict[TargetScope, Callable[[_File, int, Occ], Verdict]] = {
    "module": _module,
    "member": _member_target,
    "nested": _nested,
}

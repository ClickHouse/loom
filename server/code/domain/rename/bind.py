"""Pass B of a rename plan: each occurrence of the old name in the parsed files becomes
an edit, an unresolved site with its cause, a mention, or nothing (a use of another
definition of the name). Placement finds the target's declaration tokens first. The
parse decides; the index's edges cross-check a module target's bindings and decide a
member's only where the parse cannot type its receiver. Pure.

A member target's facts must hold its owner's name among their names, so `Owner.old`
and `x = Owner()` resolve to the owner's class, and the file of each subclass in its
family, searched for that subclass's name, so the subclass's bases are read; a subclass
whose class they do not read counts as having another base (`foreign_bases`).
"""

from __future__ import annotations

import bisect
import builtins
import re
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Literal, NamedTuple

from server.code.domain.rename.causes import ATOMIC_CAUSES
from server.code.domain.rename.facts import (
    ATTRIBUTE_LISTS,
    BUILTIN_TYPES,
    DOTTED_NAME,
    DYNAMIC_IMPORTS,
    RECEIVER_WORDS,
    RESOLVED,
    ROOT_UNREAD,
    FileFacts,
    Occ,
    Scope,
    Variable,
    VarKind,
    chain,
    class_of,
    lookup_chain,
    method_of,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import CALL_EDGE_KINDS, Def, IndexFacts, strong
from server.code.domain.rename.modules import (
    ModuleSet,
    Resolver,
    imported_only,
    indexed_modules,
    may_export,
    names_module,
    names_rooted_module,
    receiver_specs,
)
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
# What reads an attribute named by a string, by its callee's last segment or two, or the
# namespace a subscript reads (`vars(x)["a"]`): the string is the name, not a mention.
_ATTR_LOOKUPS = frozenset(
    {
        "getattr",
        "hasattr",
        "setattr",
        "delattr",
        "attrgetter",
        "methodcaller",
        "patch.object",
        "vars",
        "__dict__",
    }
)
# ... and what reads a module, a fixture or a global by name.
_NAME_LOOKUPS = _ATTR_LOOKUPS | {
    "import_module",
    "__import__",
    "getfixturevalue",
    "globals",
    "locals",
}
# A free read finds a builtin when no star import supplies the name.
_BUILTINS = frozenset(dir(builtins))
# Bases every class may have that define no member a rename could collide with.
BASE_ALLOWLIST = frozenset(
    {"object", "ABC", "abc.ABC", "Generic", "typing.Generic", "Protocol", "typing.Protocol"}
)
_MENTION_ROLES = frozenset({"string", "comment", "jsx_text", "text"})
# Roles of a token the parse reads as code: in a stale file, one it finds no use of the
# target may still be one.
_CODE_ROLES = RESOLVED | {"decl", "import_spec", "reexport_spec", "member"}
# The strings and comments _MEMBER_ROLES leaves: a mention for a member or nested target.
_TEXT_ROLES = _MENTION_ROLES | {
    "string_exact",
    "string_dotted",
    "string_annotation",
    "type_name",
    "all_entry",
    "fixture_mark",
}
_FIXTURE_EDGE = 0.8  # own module or a conftest on the way up: pytest's nearest fixture
_WEAK_EDGE = 0.6  # a fixture of that name found only repo-wide
_SUPER_ARGS = re.compile(r"super\(\s*(\w+)\s*,\s*(\w+)\s*\)")  # super(C, self)
_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")
_TARGET_SCOPE: dict[str, TargetScope] = {"module": "module", "class": "member", "object": "member"}
_LINE = attrgetter("line")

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


class Unresolved(NamedTuple):
    """A site the agent decides, with its cause; line 0 for a whole file."""

    path: str
    line: int
    cause: str


@dataclass(slots=True)
class Sites:
    edits: dict[str, list[Edit]] = field(default_factory=dict)  # path -> edits by position
    unresolved: list[Unresolved] = field(default_factory=list)
    mentions: list[tuple[str, int]] = field(default_factory=list)
    # path -> the variables a file that keeps its edits renames: the target's, and the
    # parameters that request a fixture target
    targets: dict[str, frozenset[int]] = field(default_factory=dict)
    # path -> the free reads a file that keeps its edits renames because a star import
    # supplies the target (Occ indexes)
    star_reads: dict[str, tuple[int, ...]] = field(default_factory=dict)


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
    row's line. An import that binds the same variable (a try/except fallback) declares
    nothing: `bind` reads it; nor does a type parameter, which the index does not hold.
    None when no token is found (`definition_not_placed`)."""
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
                imported = any(imp.decl == i for imp in v.imports)
                typed = ff.scopes[v.scope].kind == "annotation"
                if (
                    not (imported or typed)
                    and _owners(ff, v.scope) == owners
                    and fits.intersection(v.kinds)
                ):
                    decls.add((d.path, i))
                    variables.add((d.path, v.id))
                    scopes.add((d.path, v.scope))
            elif o.role == "member" and o.name == head.name and o.line == d.start_line:
                method = method_of(ff, o)
                cls = class_of(ff, method) if method is not None else None
                if cls is not None and _owners(ff, cls.id) == owners:
                    decls.add((d.path, i))
                    scopes.add((d.path, cls.id))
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
    facts: Mapping[str, FileFacts]
    modules: ModuleSet
    resolve: Resolver  # the module a specifier names, once per (path, specifier)
    new: str
    target_ids: frozenset[str]
    other_ids: frozenset[str]
    definers: frozenset[str]  # files of other definitions of the old name
    def_paths: frozenset[str]  # the files of the target's declaration tokens
    family: frozenset[tuple[str, int, str]]  # (path, line, name) of the owner and subclasses
    # another definition of the member may come before the owner's in a family class's
    # method order: the family defines it elsewhere too, or a subclass has another base
    overrides: bool
    # (path, class) of each class outside the family that defines the old name
    other_owners: frozenset[tuple[str, str]]


@dataclass(slots=True)
class _File:
    plan: _Plan
    path: str
    ff: FileFacts
    targets: frozenset[int]  # target variables here
    owner_vars: frozenset[int]  # a member target's owner class, bound or imported here
    unbound: frozenset[int]
    # Occ index -> module: the imports that bind a variable the target is declared by here
    imports: dict[int, str]
    by_scope: dict[tuple[int, str], tuple[Variable, ...]]
    star: Verdict  # a module target: what a free read of the old name is, by `_star`
    # a module target: the module-scope variables of the old name a star import of the
    # set competes with, by `_star`
    rivals: frozenset[int]

    def module_var(self, name: str) -> Variable | None:
        found = self.by_scope.get((0, name), ())
        return found[0] if found else None


def bind(
    place: Placement,
    ix: IndexFacts,
    facts: Mapping[str, FileFacts],
    candidates: Set[str],
    states: Mapping[str, str],
    modules: ModuleSet,
    resolve: Resolver,
    new: str,
) -> Sites:
    """Every occurrence of the old name in the `candidates` of `facts` as an edit, an
    unresolved site or a mention. The rest of `facts` are files the module set followed,
    which hold no occurrence of the name: one that could not be read has nothing to
    rename. `states` names the files that are `changed` locally or `index_stale`; any
    other file is current. `modules` is the module set of the old name for a module
    target and of the owner for a member target, and `resolve` the resolver it was
    built with."""
    classes = (ix.family.owner, *ix.family.subclasses) if ix.family is not None else ()
    mixed = foreign_bases(ix, facts)
    overridden = ix.family is not None and bool(ix.family.overriders or ix.family.overridden)
    plan = _Plan(
        place=place,
        ix=ix,
        facts=facts,
        modules=modules,
        resolve=resolve,
        new=new,
        target_ids=ix.target_ids(),
        other_ids=ix.other_ids(),
        definers=frozenset(d.path for d in ix.same_name) - modules.paths,
        def_paths=frozenset(p for p, _ in place.decls),
        family=frozenset((d.path, d.start_line, d.name) for d in classes),
        overrides=bool(mixed) or overridden,
        other_owners=_other_owners(ix, facts, classes),
    )
    # Only a module target is imported; a nested one is named in its own file alone.
    module, nested = place.scope == "module", place.scope == "nested"
    targets = _by_path(place.variables | modules.import_vars if module else place.variables)
    owners = _by_path(
        place.owner_vars | modules.import_vars | modules.aliases if place.scope == "member" else ()
    )
    unbound = _by_path(modules.unbound_vars)
    imports: dict[str, dict[int, str]] = {}  # path -> `_File.imports`
    for path, v in place.variables:
        for imp in facts[path].variables[v].imports:
            imports.setdefault(path, {})[imp.decl] = imp.module_spec
    sites = Sites()
    for path, ff in sorted(facts.items()):
        if path not in candidates:
            continue
        if ff.status != "ok":
            if not nested or path in plan.def_paths:
                cause = "file_too_large" if ff.status == "too_large" else ff.status
                sites.unresolved.append(Unresolved(path, 0, cause))
            continue
        mine, by_scope = targets.get(path, frozenset()), variables_by_scope(ff)
        star, rivals = _star(plan, path, ff, by_scope, mine) if module else (_OTHER, frozenset())
        f = _File(
            plan=plan,
            path=path,
            ff=ff,
            targets=mine,
            owner_vars=owners.get(path, frozenset()),
            unbound=unbound.get(path, frozenset()),
            imports=imports.get(path, {}),
            by_scope=by_scope,
            star=star,
            rivals=rivals,
        )
        _bind_file(f, states.get(path, ""), sites)
    sites.unresolved.extend(_family_sites(ix, mixed))
    sites.unresolved = sorted(set(sites.unresolved))
    sites.mentions = sorted(set(sites.mentions))
    return sites


def _other_owners(
    ix: IndexFacts, facts: Mapping[str, FileFacts], family: Iterable[Def]
) -> frozenset[tuple[str, str]]:
    """(path, class) of each class outside the family that defines the old name, where its
    file's parse reads a class of that name: a nested def's enclosing function is none."""
    mine = {(d.path, d.name) for d in family}
    out = set()
    for d in ix.same_name:
        cls = d.parent.rpartition("::")[2] if "::" in d.parent else ""
        ff = facts.get(d.path)
        if not cls or ff is None or (d.path, cls) in mine:
            continue
        if any(s.kind == "class" and s.owner == cls for s in ff.scopes):
            out.add((d.path, cls))
    return frozenset(out)


def _by_path(pairs: Iterable[tuple[str, int]]) -> dict[str, frozenset[int]]:
    """(path, id) pairs grouped by path."""
    out: dict[str, set[int]] = {}
    for path, n in pairs:
        out.setdefault(path, set()).add(n)
    return {path: frozenset(ns) for path, ns in out.items()}


def foreign_bases(
    ix: IndexFacts, facts: Mapping[str, FileFacts]
) -> dict[tuple[str, int], tuple[str, ...]]:
    """(path, line) of each subclass in a member target's family with a base that names
    no class of the family and is not allowlisted, with the last names of those bases
    (`Mixin` of `pkg.Mixin`). Such a base may come before the owner in the method order
    of the subclass and of its instances, and may define the old or the new name. A base
    the parse cannot name (`*bases`, a call) is '', which may be any class; so are the
    bases of a subclass whose class the facts do not read cleanly: its file was not
    parsed, was not searched for its name, or holds syntax errors."""
    if ix.family is None:
        return {}
    names = {ix.family.owner.name, *(d.name for d in ix.family.subclasses)}
    out = {}
    for d in ix.family.subclasses:
        ff = facts.get(d.path)
        scopes = ff.scopes if ff is not None and not ff.has_error else ()
        cls = next(
            (s for s in scopes if (s.kind, s.line, s.owner) == ("class", d.start_line, d.name)),
            None,
        )
        bases = [_base_name(b) for b in cls.bases] if cls is not None else [""]
        foreign = tuple(
            last
            for n in bases
            if n not in BASE_ALLOWLIST
            and (last := n.rpartition(".")[2] if DOTTED_NAME.fullmatch(n) else "") not in names
        )
        if foreign:
            out[d.path, d.start_line] = foreign
    return out


def _base_name(written: str) -> str:
    """A base as written, without its type arguments: `Generic` of `Generic[T]`."""
    return written.partition("[")[0].strip()


def _family_sites(
    ix: IndexFacts, mixed: Mapping[tuple[str, int], tuple[str, ...]]
) -> list[Unresolved]:
    """The family's other definitions of the member, and its subclasses with another
    base, which may hold one."""
    if ix.family is None:
        return []
    out = [
        Unresolved(d.path, d.start_line, cause="override_family")
        for d in (*ix.family.overriders, *ix.family.overridden)
    ]
    out += [Unresolved(path, line, cause="override_family") for path, line in mixed]
    if set(ix.family.external_bases) - BASE_ALLOWLIST:
        head = ix.target[0]
        out.append(Unresolved(head.path, head.start_line, cause="external_base"))
    return out


def _bind_file(f: _File, state: str, sites: Sites) -> None:
    """One file's occurrences, then its state and atomicity: a file with an atomic site,
    or with any site on a target variable, keeps none of its edits, since a partly
    renamed file neither parses nor resolves."""
    p, ff = f.plan, f.ff
    classify = _CLASSIFIERS[p.place.scope]
    edits: list[Edit] = []
    star_reads: list[int] = []
    unresolved: list[Unresolved] = []
    renamed: set[int] = set()  # the variables of the edits
    atomic = False
    file_cause = None
    if state == "changed":
        file_cause = "changed_since_index"
    elif state == "index_stale":
        file_cause = "index_stale_file"
    elif ff.has_error:
        file_cause = "parse_failed"
    # A code occurrence classified as no use of the target may still be one: a stale
    # file's imports resolve against its indexed blob's include edges, and a syntax
    # error's recovery may swallow the binding a name reads. Only its definition file
    # names a nested target, and that file resolves without include edges.
    doubt = file_cause if file_cause in ("index_stale_file", "parse_failed") else None
    if p.place.scope == "nested" and (doubt == "index_stale_file" or f.path not in p.def_paths):
        doubt = None
    for i, o in enumerate(ff.occs):
        if o.name != p.place.old:
            continue
        what, text = classify(f, i, o)
        if what == EDIT and file_cause:
            what, text = SITE, file_cause
        elif what == OTHER and doubt and o.role in _CODE_ROLES:
            what, text = SITE, doubt
        if what == EDIT:
            edits.append((o.line, o.col, o.end_col, text))
            if o.var >= 0:
                renamed.add(o.var)
            elif o.role in RESOLVED:  # a free read: a star import supplies it
                star_reads.append(i)
        elif what == SITE:
            unresolved.append(Unresolved(f.path, o.line, text))
            on_target = o.var in f.targets
            atomic |= on_target or (text in ATOMIC_CAUSES and text != "ambiguous_binding")
        elif what == MENTION:
            sites.mentions.append((f.path, o.line))
    if atomic:
        unresolved += [Unresolved(f.path, n, cause="file_not_edited") for n, *_ in edits]
        edits, star_reads = [], []
    sites.unresolved.extend(unresolved)
    if edits:
        sites.edits[f.path] = sorted(edits)
        sites.targets[f.path] = f.targets | renamed
    if star_reads:
        sites.star_reads[f.path] = tuple(star_reads)


# ---------------------------------------------------------------------------- module targets


def _module(f: _File, i: int, o: Occ) -> Verdict:
    """An edit is checked against the edges on its line, except a declaration token of
    the target: the edges on its line say what the line calls (`session = db.session()`),
    not what it declares."""
    got = _MODULE_ROLES.get(o.role, _by_mention)(f, i, o)
    if got[0] == EDIT:
        if (f.path, i) in f.plan.place.decls:
            return _flagged(f, o) or got
        return _flagged(f, o) or _cross_checked(f, o) or got
    if got == _OTHER and o.call and _compiler_edge_into_target(f, o):
        return SITE, "ambiguous_binding"
    return got


def _by_mention(f: _File, i: int, o: Occ) -> Verdict:
    return _MENTION if o.role in _MENTION_ROLES else _OTHER


def _bound(f: _File, i: int, o: Occ) -> Verdict:
    """A declaration or a read of a variable: the target's, an unbound import's, or
    a free name a star import may supply. An import beside the target's definition
    binds the target's name from another module unless that module is in the set."""
    p = f.plan
    if (spec := f.imports.get(i)) is not None:
        return (EDIT, p.new) if _into(f, [spec])[0] else (SITE, "unbound_import")
    if (f.path, i) in p.place.decls or o.var in f.targets:
        return EDIT, f"{o.name}: {p.new}" if o.role == "shorthand" else p.new
    if p.place.kind == "fixture" and o.var >= 0 and "param" in f.ff.variables[o.var].kinds:
        return _fixture_request(f, f.ff.variables[o.var])
    if o.var in f.unbound:
        return SITE, "unbound_import"
    if o.var in f.rivals:
        return SITE, "star_import"
    return f.star if o.var < 0 and o.role in RESOLVED else _OTHER


def _star(
    p: _Plan,
    path: str,
    ff: FileFacts,
    by_scope: Mapping[tuple[int, str], tuple[Variable, ...]],
    targets: frozenset[int],
) -> tuple[Verdict, frozenset[int]]:
    """What a free read of the old name is in a file with star imports, and the file's
    other module-scope variables of the name a star import of the set competes with.
    A free read is the target's when exactly one star import reaches the module set,
    none of the others may export another binding of the name (another definer's file,
    or `may_export`), and the name is no builtin, which the read finds when the module's
    `__all__` keeps the star import from supplying it. A variable competes because which
    binding a read finds depends on the statements' order, or on whether the star import
    ran (a try/except fallback)."""
    found = [p.resolve(path, s, ff.grammar) for s in ff.star_specs]
    others = [r for r in found if r.path not in p.modules.paths]
    reach = len(found) - len(others)
    own = by_scope.get((0, p.place.old), ()) if reach else ()
    rivals = frozenset(v.id for v in own if v.id not in targets)
    sure = reach == 1 and p.place.old not in _BUILTINS
    if sure and not any(
        r.path in p.definers or may_export(p.place.old, r, p.facts) for r in others
    ):
        return (EDIT, p.new), rivals
    return ((SITE, "star_import") if found else _OTHER), rivals


def _into(f: _File, specs: Iterable[str]) -> list[bool]:
    """For each module specifier written in `f`, whether it names a file of the set."""
    p = f.plan
    return [p.resolve(f.path, s, f.ff.grammar).path in p.modules.paths for s in specs]


def _import_spec(f: _File, i: int, o: Occ) -> Verdict:
    """`X` of `from m import X as Y`: the alias stays, and `X` is renamed when `m` is in
    the set."""
    if (f.path, i) in f.plan.modules.unbound_sites:
        return SITE, "unbound_import"
    return (EDIT, f.plan.new) if o.spec and _into(f, [o.spec])[0] else _OTHER


def _reexport(f: _File, i: int, o: Occ) -> Verdict:
    return (EDIT, f.plan.new) if (f.path, i) in f.plan.modules.reexports else _OTHER


def _module_member(f: _File, i: int, o: Occ) -> Verdict:
    """`pm.Foo`: the target's when every import of the receiver names a module in the
    set; left to the agent when only some do, when the receiver's root is bound other
    than by an import too (`models = load()`, an `except ImportError:` fallback), when it
    starts with a module imported by a computed name (`importlib.import_module(x).Foo`),
    or when its root's bindings were not read."""
    dynamic = o.receiver.partition("(")[0].strip() in DYNAMIC_IMPORTS
    if dynamic or o.receiver_var == ROOT_UNREAD:
        return SITE, "dynamic_dispatch"
    if o.receiver_var < 0:
        return _OTHER
    v = f.ff.variables[o.receiver_var]
    if v.dynamic_module:
        return SITE, "dynamic_dispatch"
    if (f.path, i) in f.plan.modules.unbound_sites:
        return SITE, "unbound_import"
    into = _into(f, receiver_specs(v, o.receiver))
    if not any(into):
        return _OTHER
    if not imported_only(v):
        return SITE, "dynamic_dispatch"
    return (EDIT, f.plan.new) if all(into) else (SITE, "unbound_import")


def _all_entry(f: _File, i: int, o: Occ) -> Verdict:
    """An `__all__` entry exports the target from a file of the set, and whatever an
    unbound import binds from a file that holds one. In a file outside the set that
    binds no module-level variable of the name, it exports what a star import supplies,
    as a free read there reads it; with no star import, what the module's `__getattr__`
    returns (PEP 562), which may be the target."""
    v = f.module_var(o.name)
    if v is not None and v.id in f.unbound:
        return SITE, "unbound_import"
    if v is not None and v.id in f.rivals:
        return SITE, "star_import"
    if f.path in f.plan.modules.paths:
        return EDIT, f.plan.new
    if v is not None:
        return _OTHER
    return f.star if f.ff.star_specs else (SITE, "name_in_string")


def _dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Foo"` (a `mock.patch` target) names the module it is defined in, and
    `"pkg.models.Foo.save"` a method of it."""
    return _string_module(f, o.spec, o.name)


def _string_module(f: _File, dotted: str, segment: str) -> Verdict:
    """A module named in a string, then `segment`: the set's when one of its files is that
    module under a root the ladder never skips. Left to the agent when a file's module
    only ends with it (`json` beside `app/utils/json.py`), since the string may name
    another module, and when `<dotted>.<segment>` is an indexed module: an import, and so
    `pkgutil.resolve_name` and `mock.patch`, finds a submodule before an attribute of its
    name, and the string may be that module's path (`"myproj.app"` beside
    `myproj/__init__.py`'s `from .app import app`). A module outside the set is left to
    the agent too when the set cannot tell what it exports: a file the set lost, or an
    indexed module that was not read or did not parse, which may re-export the target
    through a star import."""
    p = f.plan
    ix, roots = p.ix, p.ix.roots.get(f.path, ())
    paths = [m for m in p.modules.paths if names_module(m, dotted)]
    if not paths:
        lost = any(names_module(m, dotted) for m in p.modules.lost)
        unread = any(
            m not in p.facts or p.facts[m].status != "ok"
            for m in indexed_modules(f.path, dotted, roots, ix.indexed)
        )
        return (SITE, "name_in_string") if lost or unread else _MENTION
    submodule = indexed_modules(f.path, f"{dotted}.{segment}", roots, ix.indexed)
    if not submodule and any(names_rooted_module(f.path, m, dotted, roots) for m in paths):
        return EDIT, p.new
    return SITE, "name_in_string"


def _annotation(f: _File, i: int, o: Occ) -> Verdict:
    """A string annotation reads the name late, from the scopes around it, as a type
    checker does: a class body or a function that binds the name holds another object.
    The exact name of the target is renamed inside its quotes; within a larger
    annotation, naming an unbound import, or bound in no scope, it is left to the agent."""
    v = _type_var(f, o.scope, o.name)
    if v is None:
        return SITE, "annotation_string"
    if v.id in f.unbound:
        return SITE, "unbound_import"
    if v.id in f.rivals:
        return SITE, "star_import"
    if v.id not in f.targets:
        return _OTHER
    return (EDIT, f.plan.new) if o.spec == o.name else (SITE, "annotation_string")


def _lookup(lookups: frozenset[str]) -> Callable[[_File, int, Occ], Verdict]:
    """A string that reads a name: one of `lookups` by its callee's last segment
    (`getattr`) or last two (`mock.patch.object`)."""

    def rule(f: _File, i: int, o: Occ) -> Verdict:
        parts = o.call_name.rsplit(".", 2)
        hit = parts[-1] in lookups or ".".join(parts[-2:]) in lookups
        return (SITE, "name_in_string") if hit else _MENTION

    return rule


def _type_name(f: _File, i: int, o: Occ) -> Verdict:
    """The first argument of a call that makes a type, `Foo = namedtuple("Foo", ...)`:
    the type's own name, renamed with the variable the assignment binds. Any other first
    argument of such a call names a type by a string, for the agent."""
    bound = f.by_scope.get((o.scope, o.name), ()) if o.spec == o.name else ()
    if not bound:
        return SITE, "name_in_string"
    return (EDIT, f.plan.new) if any(v.id in f.targets for v in bound) else _OTHER


def _keyword(f: _File, i: int, o: Occ) -> Verdict:
    """A keyword argument names an attribute of what `mock.patch.multiple` patches; for
    a Python class's field it may set the field; else it is another function's."""
    callee = o.receiver.rsplit(".", 2)
    if callee[-2:] == ["patch", "multiple"]:
        return SITE, "name_in_string"
    field_target = f.plan.place.kind in _FIELD_KINDS and f.ff.grammar == "python"
    if field_target and f.plan.place.scope == "member":
        return SITE, "keyword_argument"
    return _OTHER


def _fixture_mark(f: _File, i: int, o: Occ) -> Verdict:
    """`usefixtures("old")` requests a fixture target declared without `name=`, through
    the index's edges from the function it decorates; a mark with no such edge, on a
    class or in `pytestmark`, is left to check."""
    p = f.plan.place
    if p.kind != "fixture" or p.fixture_name:
        return _MENTION
    by_edges = _fixture_edges(f, o.mark_line) if o.mark_line else None
    return by_edges or (SITE, "weak_binding")


_MODULE_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    **dict.fromkeys(("decl", "ref", "type_ref", "export_spec", "shorthand"), _bound),
    "import_spec": _import_spec,
    "reexport_spec": _reexport,
    "member": _module_member,
    "all_entry": _all_entry,
    "string_dotted": _dotted,
    "string_annotation": _annotation,
    "type_name": _type_name,
    "kwarg": _keyword,
    "string_exact": _lookup(_NAME_LOOKUPS),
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


def _fixture_edges(f: _File, line: int) -> Verdict | None:
    """What the index's `fixture_use` edges from the function defined on `line` say of
    its request of the old name. One from its own module or a conftest on the way up
    binds it: to the target, an edit; to another fixture of the name, no use of the
    target. A fixture of the name found only repo-wide is left to check; None with no
    edge."""
    p = f.plan
    hits = [e for e in p.ix.edges_at.get((f.path, line), ()) if e.kind == "fixture_use"]
    mine = max((e.confidence for e in hits if e.to_id in p.target_ids), default=-1.0)
    other = max((e.confidence for e in hits if e.to_id in p.other_ids), default=-1.0)
    if mine >= _FIXTURE_EDGE:
        return EDIT, p.new
    if other >= _FIXTURE_EDGE:
        return _OTHER
    return (SITE, "weak_binding") if mine >= _WEAK_EDGE else None


def _fixture_request(f: _File, param: Variable) -> Verdict:
    """A parameter named like a fixture target is a request of it as the index's edges
    from its function say; with no edge, one of a test, or of a fixture in a test path,
    is left to check. A fixture declared with `name=` is requested by that name instead."""
    if f.plan.place.fixture_name:
        return _OTHER
    fn = f.ff.scopes[param.scope]
    by_edges = _fixture_edges(f, fn.line)
    if by_edges is not None:
        return by_edges
    test = fn.owner.startswith("test") or (fn.fixture and _TEST_PATH.search(f.path))
    return (SITE, "weak_binding") if test else _OTHER


# ---------------------------------------------------------------------------- member targets


def _member_target(f: _File, i: int, o: Occ) -> Verdict:
    p = f.plan
    if i in f.imports:  # binds the member's name from a module
        return SITE, "unbound_import"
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
    index's call edges on the line; else the receiver's type is unknown. `self.old` and
    `super().old` in a family class reach the target unless another definition of the
    member may come first in the method order (`_Plan.overrides`). `self.old` in a class
    outside the family that does not define the name may still reach the target,
    through a mixin or a subclass deeper than the family reads."""
    p = f.plan
    method = method_of(f.ff, o) if o.receiver in RECEIVER_WORDS else None
    if method is not None:
        home = class_of(f.ff, method)
        if _in_family(f, home):
            return (SITE, "override_family") if p.overrides else (EDIT, p.new)
        if (home.id, p.place.old) in f.by_scope or (f.path, home.owner) in p.other_owners:
            return _OTHER
    if "super" in (o.call_name, o.receiver):
        cls = _super_class(f, o)
        bases = cls.bases if cls is not None and _in_family(f, cls) else ()
        if any(_base_name(b).rpartition(".")[2] == p.place.owner for b in bases):
            return (SITE, "override_family") if p.overrides else (EDIT, p.new)
    typed = _typed(f, o)
    return typed if typed is not None else _by_edges(f, o)


def _super_class(f: _File, o: Occ) -> Scope | None:
    """The class whose bases a `super` receiver reads: `super()` in one of its methods,
    or `super(C, self)` naming the method's class and receiver."""
    method = next((s for s in chain(f.ff.scopes, o.scope) if s.receiver), None)
    if method is None:
        return None
    cls = class_of(f.ff, method)
    if o.receiver in ("super()", "super"):
        return cls
    args = _SUPER_ARGS.fullmatch(o.receiver)
    return cls if args is not None and args.groups() == (cls.owner, method.receiver) else None


def _names_owner(f: _File, v: Variable, dotted: str) -> bool:
    """Whether `dotted`, read through the variable `v` of its root, is the owner class:
    the owner's own name, or `mod.Owner` with every import of `mod` the owner's module.
    A variable bound both by the owner's class or import and by anything else
    (`Owner = wrap(Owner)`, an `except ImportError:` fallback) may be another object."""
    if dotted == v.name:
        return v.id in f.owner_vars and (imported_only(v) or v.kinds == ("class",))
    head, _, last = dotted.rpartition(".")
    owner = last == f.plan.place.owner and imported_only(v)
    into = _into(f, receiver_specs(v, head)) if owner else []
    return bool(into) and all(into)


def _typed(f: _File, o: Occ) -> Verdict | None:
    """The receiver's class when the parse knows it: the owner (an edit), a builtin or
    another class that defines the name (no use of the target), or None. A receiver
    that calls the owner (`Owner().old`) is an instance of it."""
    if o.receiver_var < 0:
        return None
    v = f.ff.variables[o.receiver_var]
    if _names_owner(f, v, o.call_name or o.receiver):
        return EDIT, f.plan.new
    if o.receiver != v.name or not v.value_type:
        return None
    vt = v.value_type
    if vt in BUILTIN_TYPES:
        return _OTHER
    cls = _type_var(f, v.scope, vt.partition(".")[0])
    if cls is not None and _names_owner(f, cls, vt):
        return EDIT, f.plan.new
    return _OTHER if cls is not None and _other_class(f, cls, vt) else None


def _other_class(f: _File, cls: Variable, dotted: str) -> bool:
    """Whether `dotted`, read through `cls`, the variable of its root, is a class outside
    the family that defines the old name (`_Plan.other_owners`). A class this file binds
    other than by an import is matched by its own name in this file; an imported one by
    the file each import of it resolves to and its name there, and is no match when one
    resolves to no file."""
    p = f.plan
    head, _, last = dotted.rpartition(".")
    if head:  # `mod.Other` through `import pkg.mod as mod`
        pairs = [(spec, last) for spec in receiver_specs(cls, head)]
    else:
        pairs = [(imp.module_spec, imp.imported) for imp in cls.imports]
    found = [(p.resolve(f.path, spec, f.ff.grammar), name) for spec, name in pairs]
    imported = all(r.kind == "path" and (r.path, name) in p.other_owners for r, name in found)
    if not imported_only(cls):  # bound here other than by an import
        return not head and (f.path, dotted) in p.other_owners and imported
    return bool(found) and imported


def _type_var(f: _File, scope: int, root: str) -> Variable | None:
    """The variable a type's root names from `scope`, read late: a binding anywhere in a
    scope the read sees counts. None when the file binds none."""
    for s in lookup_chain(f.ff.scopes, scope):
        if found := f.by_scope.get((s.id, root)):
            return found[0]
    return None


def _by_edges(f: _File, o: Occ) -> Verdict:
    p = f.plan
    hits = [e for e in p.ix.edges_at.get((f.path, o.line), ()) if e.kind in CALL_EDGE_KINDS]
    sure = [e for e in hits if strong(e, f.path, p.ix.scip_stale)]
    into_target = any(e.to_id in p.target_ids for e in sure)
    elsewhere = any(e.to_id in p.other_ids for e in sure)
    if into_target and elsewhere:
        return SITE, "ambiguous_binding"
    if (into_target or elsewhere) and _alone(f.ff, o):
        return (EDIT, p.new) if into_target else _OTHER
    if any(e.to_id in p.target_ids for e in hits) and not into_target:
        return SITE, "weak_binding"
    return SITE, "dynamic_dispatch"


def _alone(ff: FileFacts, o: Occ) -> bool:
    """Whether `o` is the only member occurrence of its name on its line: an edge on the
    line then binds it."""
    lo = bisect.bisect_left(ff.occs, o.line, key=_LINE)
    hi = bisect.bisect_right(ff.occs, o.line, lo=lo, key=_LINE)
    return sum(x.role == "member" and x.name == o.name for x in ff.occs[lo:hi]) == 1


def _structural(f: _File, i: int, o: Occ) -> Verdict:
    owner = f.plan.ix.family.owner.kind if f.plan.ix.family is not None else ""
    return (SITE, "structural_member") if owner in ("interface", "type") else _OTHER


def _member_dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Owner.old"` names the member through its class's module, and
    `"pkg.sub.Sub.old"` through a subclass in its family, which inherits it, for the
    agent."""
    module, _, cls = o.spec.rpartition(".")
    if cls == f.plan.place.owner:
        return _string_module(f, module, cls)
    return (SITE, "name_in_string") if any(n == cls for *_, n in f.plan.family) else _MENTION


_MEMBER_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    "member": _member_access,
    "key": _structural,
    "kwarg": _keyword,
    "type_name": _type_name,
    "string_exact": _lookup(_ATTR_LOOKUPS | ATTRIBUTE_LISTS),
    "string_dotted": _member_dotted,
    "fixture_mark": _fixture_mark,
}


# ---------------------------------------------------------------------------- nested targets


def _nested(f: _File, i: int, o: Occ) -> Verdict:
    """A definition inside a function: only its own file can name it."""
    if i in f.imports:  # binds the name from a module
        return SITE, "unbound_import"
    if (f.path, i) in f.plan.place.decls or (o.var >= 0 and o.var in f.targets):
        return _flagged(f, o) or (EDIT, f.plan.new)
    if o.role == "type_name" and f.path in f.plan.def_paths:
        return _type_name(f, i, o)
    return _MENTION if o.role in _TEXT_ROLES else _OTHER


_CLASSIFIERS: dict[TargetScope, Callable[[_File, int, Occ], Verdict]] = {
    "module": _module,
    "member": _member_target,
    "nested": _nested,
}

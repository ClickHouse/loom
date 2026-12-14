"""Which import bindings of a name are the rename target. An import's module resolves to
a repository file with the index's own import ladder, the importer's manifest and
conftest roots included, run against the file's include edges and the indexed package
markers of the directories above it, as the ingest ran it; a dotted name read through a
package (`pkg.models` after `import pkg`) is its indexed submodule. An include whose
module only ends with an absolute specifier, under no root the ladder knows, leaves it
unbound, since another module of the name may be meant. A binding is the target's when
that file defines or re-exports the name: the module set, grown to a fixpoint through
re-exports and star imports. The set holds a file only when what it exports under the
name is proven: a star import of a module outside the set may bind any name, since facts
see neither its `__all__` nor what it sets through `globals()`, and so may the file's own
`exec` (`binds_unseen`); a binding beside an import or a declaration may leave another
object. `from pkg import Foo` names the target through `pkg` only: when `pkg/Foo.py` is
a submodule, it binds that module. Pure.

Python is resolved here; TypeScript and JavaScript add their ladder to `_RESOLVERS`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from server.code.domain.extract.lang_python import (
    STUB_SCOPE,
    first_present_candidate,
    join_spec,
    module_files,
    module_scope,
    roots_for,
)
from server.code.domain.rename.facts import DOTTED_NAME, FileFacts, Variable
from server.code.domain.rename.limits import MAX_FOLLOW


@dataclass(frozen=True, slots=True)
class Resolved:
    # unbound: should or may name a repository file, and no include is sure to be it
    kind: Literal["path", "external", "unbound"]
    path: str = ""


EXTERNAL = Resolved("external")  # a package, the standard library
UNBOUND = Resolved("unbound")
# (path, module specifier written there, the file's grammar) -> what it names
Resolver = Callable[[str, str, str], Resolved]
# (path, file facts, module specifiers written there) -> what each names
_Resolve = Callable[[str, FileFacts, Iterable[str]], list[Resolved]]


@dataclass(frozen=True, slots=True)
class ModuleSet:
    paths: frozenset[str]  # the files that define or re-export the name
    # the definition files the set traces (`_traced`): a dotted string names the target
    # only through one of them
    defs: frozenset[str]
    star_paths: frozenset[str]  # the files of `paths` with a star import of one of them
    import_vars: frozenset[tuple[str, int]]  # (path, variable id): imports of the target
    # (path, variable id): `from m import X as Y` of the target, which binds another name
    aliases: frozenset[tuple[str, int]]
    reexports: frozenset[tuple[str, int]]  # (path, occ index): `export {X} from` of the target
    # (path, variable id): imports of the name whose module is unbound (`Resolved`), is
    # not read yet (in `follow`), was not read or parsed, or is lost (it exports the name
    # from what cannot be traced); whose imports disagree (a try/except fallback from
    # another module); or that are bound other than by imports, sit at module scope
    # beside a star import of a module outside the set, or are bound in a class body,
    # whose reads go through `self` or the class
    unbound_vars: frozenset[tuple[str, int]]
    # (path, occ index): an aliased import or a module's member of the name whose module
    # is not read yet, was not read or parsed, or is lost; or a member through a receiver
    # that may be a module of the set another repository module holds (`_held_module`)
    unbound_sites: frozenset[tuple[str, int]]
    # the files outside `paths` that may export the target under its name in a way the
    # set cannot trace, so a dotted string naming one is left to the agent: a definition
    # file the set cannot trace or its stub twin with no declaration (`_traced`), and the
    # files `_pending` loses
    lost: frozenset[str]
    # indexed files to parse for the name and call again with: until they are read, the
    # imports through them are unbound
    follow: tuple[str, ...]


def module_name(path: str) -> str:
    """The module a Python file is to an import: `pkg/__init__.py` and `pkg.pyi` are `pkg`."""
    return module_scope(path).removesuffix(f".{STUB_SCOPE}").removesuffix(".__init__")


def names_module(path: str, dotted: str) -> bool:
    """Whether `dotted` names the module of `path`, whole or as its trailing part."""
    mod = module_name(path)
    return bool(dotted) and (mod == dotted or mod.endswith(f".{dotted}"))


def names_rooted_module(holder: str, path: str, dotted: str, roots: tuple[str, ...]) -> bool:
    """Whether `dotted`, imported from `holder`, is the module of `path` under a root
    `holder`'s import ladder never skips: the repository root, a `src/` directory, or one
    of `roots`, the roots `holder`'s manifests and conftest files declare. The importer's
    own directory and its ancestors are roots only while they are not packages, which a
    module named in a string cannot tell."""
    mod = module_name(path)
    return any(
        mod == (f"{r.replace('/', '.')}.{dotted}" if r else dotted)
        for r in roots_for(holder, roots)
        if r in roots or r.rpartition("/")[2] in ("", "src")
    )


def indexed_modules(
    holder: str, dotted: str, roots: tuple[str, ...], indexed: Set[str]
) -> list[str]:
    """The indexed files `dotted`, imported from `holder`, may be under any root of
    `holder`'s import ladder, the `roots` its manifests and conftest files declare
    included."""
    rel = dotted.replace(".", "/")
    return [
        c
        for r in roots_for(holder, roots)
        for c in module_files(f"{r}/{rel}" if r else rel)
        if c in indexed
    ]


def _python(
    path: str, spec: str, includes: frozenset[str], roots: tuple[str, ...], indexed: Set[str]
) -> Resolved:
    # The ingest's ladder saw every live path, so the indexed package markers above the
    # importer join its includes: inside a package, `import json` never names a sibling.
    packages = _packages(path, indexed)
    present = {*includes, *(f"{d}/__init__.py" for d in packages)}
    hit = first_present_candidate(path, spec, present, roots) or _submodule(
        path, spec, present, roots, indexed
    )
    if hit:
        return Resolved("path", hit)
    # An include whose module only ends with the spec, under no root the ladder knows,
    # may be another module of that name (`app/utils/json.py` beside the standard
    # library's `json`), or a root the layout did not declare; one under a package the
    # importer sits in is neither, since the ladder never reads that package as a root.
    inside = {f"{d.replace('/', '.')}.{spec}" for d in packages}
    if spec.startswith(".") or any(
        names_module(p, spec) and module_name(p) not in inside for p in includes
    ):
        return UNBOUND
    return EXTERNAL


def _packages(path: str, indexed: Set[str]) -> list[str]:
    """The directories above `path` whose `__init__.py` is indexed, nearest first."""
    out = []
    d = path.rpartition("/")[0]
    while d:
        if f"{d}/__init__.py" in indexed:
            out.append(d)
        d = d.rpartition("/")[0]
    return out


def _submodule(
    path: str, spec: str, present: set[str], roots: tuple[str, ...], indexed: Set[str]
) -> str:
    """The indexed file of a dotted name that no include is, read through a package
    (`pkg.models` after `import pkg`): the interpreter finds a submodule in the
    directory of its package. The longest prefix the ladder resolves decides: a package
    maps the rest of the name onto its directory, a plain module holds the rest as
    attributes ('')."""
    level = len(spec) - len(spec.lstrip("."))
    parts = spec[level:].split(".")
    for k in range(len(parts) - 1, 0, -1):
        hit = first_present_candidate(path, spec[:level] + ".".join(parts[:k]), present, roots)
        if not hit:
            continue
        stem, _, init = hit.rpartition("/")
        if init not in ("__init__.py", "__init__.pyi"):
            return ""
        files = module_files(f"{stem}/{'/'.join(parts[k:])}")
        return next((c for c in files if c in indexed), "")
    return ""


_RESOLVERS: dict[str, Callable[[str, str, frozenset[str], tuple[str, ...], Set[str]], Resolved]] = {
    "python": _python
}


def resolve_spec(
    path: str,
    spec: str,
    grammar: str,
    includes: Mapping[str, frozenset[str]],
    roots: Mapping[str, tuple[str, ...]],
    indexed: Set[str],
) -> Resolved:
    """The file a module specifier written in `path` names, against `path`'s includes,
    the roots its manifests and conftest files declare, and the indexed paths."""
    return _RESOLVERS[grammar](
        path, spec, includes.get(path, frozenset()), roots.get(path, ()), indexed
    )


def resolver(
    includes: Mapping[str, frozenset[str]],
    roots: Mapping[str, tuple[str, ...]],
    indexed: Set[str],
) -> Resolver:
    """`resolve_spec` over one plan's index facts, run once per (path, specifier)."""
    memo: dict[tuple[str, str], Resolved] = {}

    def resolve(path: str, spec: str, grammar: str) -> Resolved:
        if (got := memo.get((path, spec))) is None:
            got = memo[path, spec] = resolve_spec(path, spec, grammar, includes, roots, indexed)
        return got

    return resolve


def receiver_specs(v: Variable, receiver: str) -> list[str]:
    """The module a dotted receiver names through each import of its root variable `v`:
    `pm.sub` with `import pkg.models as pm` is `pkg.models.sub`; none when it is no
    module path."""
    root, _, rest = receiver.partition(".")
    if root != v.name or not DOTTED_NAME.fullmatch(receiver):
        return []
    out = []
    for imp in v.imports:
        if imp.kind == "import":  # `import a.b` binds `a`, and `a.b` is reachable through it
            out.append(receiver)
        else:
            head = join_spec(imp.module_spec, imp.imported) if imp.imported else imp.module_spec
            out.append(f"{head}.{rest}" if rest else head)
    return out


def _imports_name(v: Variable, name: str) -> bool:
    """Every import of `v` imports `name` from its module, under any local name."""
    return bool(v.imports) and all(imp.imported == name for imp in v.imports)


def imported_only(v: Variable) -> bool:
    """Whether every binding of `v` is an import."""
    return len(v.decls) == len(v.imports)


def binds_unseen(path: str, ff: FileFacts, resolve: Resolver, paths: Set[str]) -> bool:
    """Whether what facts do not read may bind any name at module scope in `path`, after
    the file's own binding of it: a star import of a module outside `paths`, since facts
    see neither its `__all__` nor what it sets through `globals()`, or the module's own
    `exec` or write to the dict of its globals (`Scope.dynamic`)."""
    return ff.scopes[0].dynamic or any(
        resolve(path, s, ff.grammar).path not in paths for s in ff.star_specs
    )


def _stub_twin(path: str) -> str:
    if path.endswith(".pyi"):
        return path[:-1]
    return f"{path}i" if path.endswith(".py") else ""


def _may_export(name: str, r: Resolved, facts: Mapping[str, FileFacts]) -> bool:
    """Whether the module an import names may hand out a binding of `name` other than
    through its `__getattr__`: one that is no repository file, was not read or did not
    parse, binds the name at module scope, or has star imports."""
    ff = facts.get(r.path) if r.kind == "path" else None
    return (
        ff is None
        or ff.status != "ok"
        or bool(ff.star_specs)
        or any(v.scope == 0 and v.name == name for v in ff.variables)
    )


@dataclass(slots=True)
class _Growth:
    """The module set as its rounds grow it."""

    paths: set[str]  # the files that define or re-export the name
    marked: set[tuple[str, int]] = field(default_factory=set)  # imports of the target
    aliases: set[tuple[str, int]] = field(default_factory=set)  # under another name
    reexports: set[tuple[str, int]] = field(default_factory=set)  # `export {X} from`
    stars: set[str] = field(default_factory=set)  # files with a star import of `paths`


def module_set(
    name: str,
    decls: Set[tuple[str, int]],
    facts: Mapping[str, FileFacts],
    resolve: Resolver,
    followed: Set[str] = frozenset(),
) -> ModuleSet:
    """The files that define or re-export `name`, and the import variables, at module or
    function scope, whose every binding is an import of it from one of them. `decls` holds
    the (path, occ index) of the name's declaration tokens: a module target's own
    (`Placement.decls`), or its owner class's for a member target (`Placement.owner_decls`);
    their files start the set when the set can trace them (`_traced`). Imports resolve with
    `resolve`, the plan's one `resolver`. `facts` holds the parsed candidates and the files
    followed so far (`followed`, read or not); an import whose file is not in `facts` asks
    for it in `follow`, up to MAX_FOLLOW files a plan, and is unbound until it is read, or
    past that cap. Rounds run until one adds no file: the sets only grow, so there are at
    most as many rounds as files. The caller's rounds of reading `follow` and calling again
    are bounded apart (MODULE_ROUNDS)."""
    defs, untraced = _traced(name, decls, facts, resolve)
    g = _Growth(set(defs))
    parsed = [(path, ff) for path, ff in sorted(facts.items()) if ff.status == "ok"]

    def resolved(path: str, ff: FileFacts, specs: Iterable[str]) -> list[Resolved]:
        return [resolve(path, s, ff.grammar) for s in specs]

    grown = True
    while grown:
        size = len(g.paths)
        for path, ff in parsed:
            _grow(name, path, ff, resolve, g)
        grown = len(g.paths) > size
    reads = _Follow(facts, followed)
    unbound, sites, lost = _pending(name, parsed, resolved, g, reads, untraced)
    return ModuleSet(
        paths=frozenset(g.paths),
        defs=frozenset(defs),
        star_paths=frozenset(g.stars & g.paths),
        import_vars=frozenset(g.marked),
        aliases=frozenset(g.aliases),
        reexports=frozenset(g.reexports),
        unbound_vars=frozenset(unbound),
        unbound_sites=frozenset(sites),
        lost=frozenset(lost),
        follow=tuple(sorted(reads.follow)),
    )


def _traced(
    name: str, decls: Set[tuple[str, int]], facts: Mapping[str, FileFacts], resolve: Resolver
) -> tuple[set[str], set[str]]:
    """(the definition files the set starts from; the files it loses). A definition file
    is lost when its importers may read another object under the name: its module-scope
    binding of the name has a token beside the declarations (`Foo = wrap(Foo)`, a
    try/except fallback import, `del Foo`, a `global Foo` assignment in a function), it
    has none, or something facts do not read may bind it (`binds_unseen`). The stub twin
    of a definition file is traced only through declaration tokens of its own, which the
    caller folds into the target; without them it is lost, since nothing proves what the
    twin, or the module a stub describes, binds under the name."""
    tokens: dict[str, set[int]] = {}
    for path, i in decls:
        tokens.setdefault(path, set()).add(i)
    defs: set[str] = set()
    lost = {t for d in tokens if (t := _stub_twin(d)) and t not in tokens}
    for path, mine in tokens.items():
        ff = facts[path]
        own = [v for v in ff.variables if v.scope == 0 and v.name == name]
        alone = bool(own) and all(mine.issuperset(v.decls) for v in own)
        (defs if alone and not binds_unseen(path, ff, resolve, tokens.keys()) else lost).add(path)
    return defs, lost


def _grow(name: str, path: str, ff: FileFacts, resolve: Resolver, g: _Growth) -> None:
    """One round over one file: mark its imports of the target, by name or under an
    alias, and add it to `g.paths` when it re-exports the target (a Python module-level
    import of the name always does). Every import of a variable must reach the set, and
    a variable is marked, or taken as an alias, only when every binding of it is an
    import: a class or an assignment that binds it too (`class Foo(Foo)`,
    `Foo = wrap(Foo)`) may leave another object. A file whose star import reaches the
    set goes to `g.stars`, and to `g.paths` unless it binds the name itself. Which
    binding of the name a module ends with depends on its statements' order, so a
    module-level import of the target is marked, or taken as an alias, and a star import
    of it re-exported, only when nothing facts do not read may bind the name there
    (`binds_unseen`). An unmarked import is left to `_pending`, and its file is lost to
    its importers."""
    alone = not binds_unseen(path, ff, resolve, g.paths)

    def into(spec: str) -> bool:
        return resolve(path, spec, ff.grammar).path in g.paths

    for v in ff.variables:
        key = (path, v.id)
        if key in g.marked or key in g.aliases or not _imports_name(v, name):
            continue
        if not imported_only(v) or not all(into(imp.module_spec) for imp in v.imports):
            continue
        if v.scope == 0 and not alone:
            continue
        # a class-body import binds a class attribute, read through `self` or the class,
        # which no import resolution follows
        if ff.scopes[v.scope].kind == "class":
            continue
        if v.name != name:
            g.aliases.add(key)
        else:
            g.marked.add(key)
            if _reexports(ff, v):
                g.paths.add(path)
    for i, o in enumerate(ff.occs):
        if o.role == "reexport_spec" and o.name == name and into(o.spec):
            g.reexports.add((path, i))
            g.paths.add(path)
    if any(map(into, ff.star_specs)):
        g.stars.add(path)
        own = any(
            v.scope == 0 and v.name == name and (path, v.id) not in g.marked for v in ff.variables
        )
        if alone and not own:
            g.paths.add(path)


def _reexports(ff: FileFacts, v: Variable) -> bool:
    """Whether an import of `ff`'s module reaches its variable `v`: a Python module-level
    binding always does, a JavaScript one when an `export` names it."""
    return v.scope == 0 and (
        ff.grammar == "python" or any(o.role == "export_spec" and o.var == v.id for o in ff.occs)
    )


@dataclass(slots=True)
class _Follow:
    """The files the module set has read, and the indexed files it asks for."""

    facts: Mapping[str, FileFacts]
    followed: Set[str]  # the files followed so far, read or not
    follow: dict[str, None] = field(default_factory=dict)  # the files asked for

    def ask(self, found: list[Resolved]) -> None:
        """Ask for each file `found` names that is not read, up to MAX_FOLLOW a plan."""
        for r in found:
            p = r.path
            if r.kind != "path" or p in self.facts or p in self.followed or p in self.follow:
                continue
            if len(self.followed) + len(self.follow) < MAX_FOLLOW:
                self.follow[p] = None

    def all_read(self, found: list[Resolved]) -> bool:
        """Whether every file `found` names was read and parsed."""
        facts = self.facts
        return all(
            r.path in facts and facts[r.path].status == "ok" for r in found if r.kind == "path"
        )


def _pending(
    name: str,
    parsed: list[tuple[str, FileFacts]],
    resolved: _Resolve,
    g: _Growth,
    reads: _Follow,
    untraced: set[str],
) -> tuple[set[tuple[str, int]], set[tuple[str, int]], set[str]]:
    """(unbound import variables, unbound sites, lost files), asking `reads` for the
    files they need. An import of the name whose module resolves to a file not parsed
    yet asks for it, and is unbound until it is read, so that a caller's last round
    leaves no import of the target unrenamed and unlisted; one that resolves to no file,
    to a file that was followed and not read, to one that did not parse, to one past the
    follow cap, to a lost file, or to a file that may hand out the name only from a
    module `__getattr__` (`_getattr_only`) is unbound too, and so is a variable that
    only some of its imports bind to the target, or that `_grow` left unmarked: beside a
    star import of a module outside the set, bound other than by imports, or bound in a
    class body, whose reads go through `self` or the class. A file
    outside the set is lost when what it exports under the name cannot be traced: it is
    a definition file the set cannot trace (`untraced`), a star import of it reaches the
    set, its own module-level import of the name is unbound, or a star import of it
    names a lost file or one the import cannot be traced through. The modules a file
    outside the set and not lost star-imports are followed: a chain of barrels
    re-exports through files without the name. `parsed` holds the files of `reads.facts`
    that parsed, by path."""
    unbound: set[tuple[str, int]] = set()
    lost = (g.stars - g.paths) | untraced
    read: list[_Read] = []
    for path, ff in parsed:
        for v in ff.variables:
            mine = [imp.module_spec for imp in v.imports if imp.imported == name]
            if v.name != name or not mine or (path, v.id) in g.marked:
                continue
            found = resolved(path, ff, mine)
            reads.ask(found)
            exporter = path if path not in g.paths and _reexports(ff, v) else ""
            if (
                not reads.all_read(found)
                or any(r.kind == "unbound" or r.path in g.paths for r in found)
                or _getattr_only(name, path, ff, mine, found, resolved, reads.facts)
            ):
                unbound.add((path, v.id))
                if exporter:
                    lost.add(exporter)
            else:
                read.append(_Read((path, v.id), exporter, found))
    # each file outside the set with what its star imports name, when it is not lost
    stars: list[tuple[str, list[Resolved]]] = []
    for path, ff in parsed:
        if path in g.paths or path in lost or not ff.star_specs:
            continue
        found = resolved(path, ff, ff.star_specs)
        reads.ask(found)
        if not reads.all_read(found) or any(r.kind == "unbound" for r in found):
            lost.add(path)
        else:
            stars.append((path, found))
    _spread(lost, unbound, read, stars)
    return unbound, _unbound_sites(name, parsed, resolved, g, lost, reads), lost


def _getattr_only(
    name: str,
    path: str,
    ff: FileFacts,
    specs: list[str],
    found: list[Resolved],
    resolved: _Resolve,
    facts: Mapping[str, FileFacts],
) -> bool:
    """Whether the name, read from one of the modules `specs` names in `path` (`found`),
    reaches a parsed repository file that binds no module-level variable of the name,
    has no star import and has no submodule of the name: the read then finds the
    module's `__getattr__` (PEP 562), which may return the target, or fails."""
    return any(
        r.kind == "path"
        and not _may_export(name, r, facts)
        and resolved(path, ff, [join_spec(spec, name)])[0].kind != "path"
        for spec, r in zip(specs, found, strict=True)
    )


def _unbound_sites(
    name: str,
    parsed: list[tuple[str, FileFacts]],
    resolved: _Resolve,
    g: _Growth,
    lost: set[str],
    reads: _Follow,
) -> set[tuple[str, int]]:
    """(path, occ index) of each aliased import of the name and each module receiver of
    it whose module is outside the set and unbound, not read, did not parse, lost, or
    may hand out the name only from its `__getattr__` (`_getattr_only`), and of each
    module receiver that may be a module of the set a repository module holds under
    another name (`_held_module`). Their modules are asked for as an import's are."""
    sites: set[tuple[str, int]] = set()
    for path, ff in parsed:
        for i, o in enumerate(ff.occs):
            if o.name != name:
                continue
            member = o.role == "member" and o.receiver_var >= 0
            root = ff.variables[o.receiver_var] if member else None
            if o.role == "import_spec" and o.spec:
                specs = [o.spec]
            elif root is not None:
                specs = receiver_specs(root, o.receiver)
            else:
                continue
            got = resolved(path, ff, specs)
            if any(r.path in g.paths for r in got):
                continue
            reads.ask(got)
            if (
                not reads.all_read(got)
                or any(r.kind == "unbound" or r.path in lost for r in got)
                or _getattr_only(name, path, ff, specs, got, resolved, reads.facts)
                or (root is not None and _held_module(path, ff, specs, got, resolved, g))
            ):
                sites.add((path, i))
    return sites


def _held_module(
    path: str,
    ff: FileFacts,
    specs: list[str],
    got: list[Resolved],
    resolved: _Resolve,
    g: _Growth,
) -> bool:
    """Whether a module receiver that names no repository file (`got`, the files its
    `specs` name) may still be a module of the set: `models` of `from pkg import models`,
    or `pkg.models` of `import pkg`, beside no `pkg/models.py`, is what `pkg`'s module
    binds under that name, which may be a module of the set it imports
    (`from .db import models`): the segments after the longest prefix of the spec that
    names a repository file end the dotted name of a module of the set."""
    if not got or any(r.kind == "path" for r in got):
        return False
    for spec in specs:
        dots = len(spec) - len(spec.lstrip("."))  # a relative spec's own prefix
        parts = spec[dots:].split(".")
        for k in range(len(parts) - 1, -1 if dots else 0, -1):
            if resolved(path, ff, [spec[:dots] + ".".join(parts[:k])])[0].kind == "path":
                if any(names_module(m, ".".join(parts[k:])) for m in g.paths):
                    return True
                break
    return False


class _Read(NamedTuple):
    """An import of the name whose modules are read and outside the set: unbound once one
    of them is lost."""

    var: tuple[str, int]  # (path, variable id)
    exporter: str  # its file, when an import of that file reaches it; '' otherwise
    found: list[Resolved]  # the files its imports name


def _spread(
    lost: set[str],
    unbound: set[tuple[str, int]],
    read: list[_Read],
    stars: list[tuple[str, list[Resolved]]],
) -> None:
    """Grow `lost` to its fixpoint, through chains of any length: an import that names a
    lost file is unbound, and its file, when it re-exports it, is lost; so is a file of
    `stars` whose star import names a lost file."""
    grown = True
    while grown:
        size = len(lost)
        for var, exporter, found in read:
            if var not in unbound and any(x.path in lost for x in found):
                unbound.add(var)
                if exporter:
                    lost.add(exporter)
        lost.update(path for path, found in stars if any(x.path in lost for x in found))
        grown = len(lost) > size

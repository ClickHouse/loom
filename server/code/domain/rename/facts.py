"""A rename plan's facts about one file (Pass A): every occurrence of the searched names
with its syntactic role, the scope its lookup starts in and the variable it resolves to;
the scopes and variables those need; and the text of each line a site shows. Pass B
(`bind`) and the shadowing checks read them, and a cache shares them across requests
by blob id. Pure: the parse tree arrives as an argument, and the grammar's language
module (`py_scopes`) supplies the rules.

Lines are 1-based and columns 0-based byte offsets within the line.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from server.code.domain.identifiers import word_starts
from server.code.domain.rename import py_scopes
from server.code.domain.rename.limits import MAX_RECEIVER_ROOTS

FACTS_VERSION = 1  # bump when a walker's output changes: cached facts key on it

ScopeKind = Literal["module", "class", "function", "comprehension", "block", "object"]
VarKind = Literal[
    "def", "class", "param", "assign", "for", "with", "except", "walrus", "case", "del",
    "import", "import_alias", "from_import", "default_import", "namespace_import",
    "let", "const", "var", "catch", "type", "interface", "enum", "namespace", "member",
]  # fmt: skip
Role = Literal[
    "decl", "ref", "type_ref", "member", "import_spec", "export_spec", "reexport_spec",
    "key", "shorthand", "kwarg", "string_exact", "string_dotted", "string_annotation",
    "string", "comment", "jsx_text", "all_entry", "fixture_mark", "commonjs", "label", "text",
]  # fmt: skip
Status = Literal["ok", "parse_failed", "not_utf8", "too_large"]

# Roles that read a name and so resolve to a variable.
RESOLVED = frozenset({"ref", "type_ref", "shorthand", "export_spec"})
# Receiver roots that name the enclosing method's object, never a variable to look up.
RECEIVER_WORDS = frozenset({"self", "cls", "this", "super"})
LINE_TEXT_BYTES = 160


@dataclass(frozen=True, slots=True)
class Scope:
    id: int  # index in FileFacts.scopes; 0 is the module scope
    kind: ScopeKind
    parent: int  # -1 for the module scope
    start_byte: int
    end_byte: int
    line: int  # where the scope's node starts: a def's or class's own line
    owner: str  # class or function name; '' for the module, a lambda or a comprehension
    owner_decl: int  # Occ index of the owner's name token; -1 when it is no searched name
    receiver: str  # a method's first parameter ('self', 'cls'); '' otherwise
    arrow: bool  # JS arrow function: `this` passes through
    dynamic: bool  # JS: a `with` statement or a direct `eval(` call inside
    bases: tuple[str, ...]  # class scopes: the bases as written


@dataclass(frozen=True, slots=True)
class Variable:
    id: int
    name: str
    scope: int  # the scope it binds in, after `global` and `nonlocal`
    kinds: tuple[VarKind, ...]  # every way it is bound in that scope
    decls: tuple[int, ...]  # Occ indexes of its binding tokens
    module_spec: str  # import variables: the module specifier as written
    imported: str  # 'from m import X as Y' -> 'X'; '' when not imported by name
    value_type: str  # receiver typing: the callee of `x = C(...)`, or the annotation `x: C`
    dynamic_module: bool  # bound from importlib.import_module / __import__
    type_only: bool  # TS: an interface or type alias
    value_only: bool  # TS: let/const/var/function/param
    fixture_name: str  # a pytest fixture declared with `name=`: the name requests use


@dataclass(frozen=True, slots=True)
class Occ:
    line: int
    col: int
    end_col: int
    name: str  # the searched name it is (old, new, the owner, or a receiver root)
    role: Role
    scope: int  # the scope its lookup starts in
    var: int  # Variable id it binds or resolves to; -1 when free or no name use
    receiver: str  # member: the object as written; kwarg: the callee
    receiver_var: int  # Variable id of the receiver's root name; -1 unknown
    call: bool  # the callee of a call
    call_name: str  # strings: the callee of the closest call, or the subscripted value
    spec: str  # import_spec: the module; string_dotted: the path before the name;
    # string_annotation: the whole annotation


@dataclass(frozen=True, slots=True)
class FileFacts:
    path: str
    blob: str
    grammar: str
    names: tuple[str, ...]
    status: Status
    has_error: bool  # the parse holds syntax errors
    scopes: tuple[Scope, ...]
    variables: tuple[Variable, ...]
    occs: tuple[Occ, ...]  # sorted by (line, col)
    star_specs: tuple[str, ...]  # module-scope star imports, as written
    # (line, stripped text up to LINE_TEXT_BYTES) per occurrence line, sorted: a tuple,
    # since one FileFacts is shared across requests
    line_text: tuple[tuple[int, str], ...]

    def weight(self) -> int:
        """Bytes it holds, near enough for a cache's `maxweight`."""
        text = sum(len(t) for _, t in self.line_text)
        return 512 + 96 * len(self.occs) + 64 * len(self.variables) + text


class Language(Protocol):
    """A grammar's rules, as `py_scopes` implements them for Python."""

    @property
    def IDENT_TYPES(self) -> frozenset[str]: ...
    @property
    def SCOPE_KINDS(self) -> Mapping[str, ScopeKind]: ...
    def enclosing(self, node: Any) -> Any: ...
    def scope_info(
        self, node: Any, source: bytes
    ) -> tuple[Any, str, bool, bool, tuple[str, ...]]: ...
    def role(self, node: Any) -> tuple[Role, VarKind | None]: ...
    def redirect(self, node: Any) -> str: ...
    def is_call(self, node: Any, role: Role) -> bool: ...
    def receiver(self, node: Any, role: Role, source: bytes) -> tuple[str, str]: ...
    def import_spec(self, node: Any, source: bytes) -> str: ...
    def binding(
        self, node: Any, kind: VarKind, source: bytes
    ) -> tuple[str, str, str, bool, str]: ...
    def literal(self, node: Any, name: str, source: bytes) -> tuple[Role, str, str]: ...
    def star_specs(self, root: Any, source: bytes) -> tuple[str, ...]: ...
    def resolve(
        self,
        name: str,
        chain: Sequence[Scope],
        find: Callable[[int, str, int], int],
        redirected: Callable[[int, str], str],
        at: int,
    ) -> int: ...


LANGUAGES: Mapping[str, Language] = {"python": py_scopes}


@dataclass(slots=True)
class _Raw:
    """An occurrence while the walk runs, at byte offsets."""

    b0: int
    b1: int
    name: str
    role: Role
    scope: int
    kind: VarKind | None = None
    receiver: str = ""
    root: str = ""
    call: bool = False
    call_name: str = ""
    spec: str = ""
    binding: tuple[str, str, str, bool, str] = ("", "", "", False, "")


def failed_facts(
    path: str, blob: str, grammar: str, names: tuple[str, ...], status: Status
) -> FileFacts:
    """The facts of a file that could not be read: its status and nothing else."""
    return FileFacts(path, blob, grammar, names, status, False, (), (), (), (), ())


def file_facts(
    path: str, blob: str, grammar: str, source: bytes, tree: Any, names: tuple[str, ...]
) -> FileFacts:
    """Every occurrence of `names` in `source`, which `tree` is the parse of. A member's
    receiver root (`pkg` of `pkg.models.Foo`) is looked up too, for its bindings only.
    `names` holds the old and new names, and a member target's owner, whose bindings
    type receivers; a file followed for its re-exports holds only the one name."""
    walk = _Walk(LANGUAGES[grammar], grammar, source, tree.root_node)
    for name in names:
        walk.find(name, bindings_only=False)
    roots = dict.fromkeys(
        r.root
        for r in walk.raws
        if r.role == "member" and r.root and r.root not in RECEIVER_WORDS and r.root not in names
    )
    for root in list(roots)[:MAX_RECEIVER_ROOTS]:
        walk.find(root, bindings_only=True)
    return walk.facts(path, blob, names)


class _Walk:
    def __init__(self, lang: Language, grammar: str, source: bytes, root: Any) -> None:
        self.lang, self.grammar, self.source, self.root = lang, grammar, source, root
        self.raws: list[_Raw] = []
        self.redirects: dict[tuple[int, str], str] = {}
        self._scope_at: dict[tuple[int, int, int], int] = {}
        self._scopes: list[tuple[Any, int]] = []  # (node, parent id)
        self._scope(root)

    def _scope(self, node: Any) -> int:
        """The id of a scope node, numbering it and its enclosing scopes on first sight."""
        key = (node.start_byte, node.end_byte, node.kind_id)
        if (got := self._scope_at.get(key)) is None:
            parent = self._scope_of(node) if self._scopes else -1
            got = self._scope_at[key] = len(self._scopes)
            self._scopes.append((node, parent))
        return got

    def _scope_of(self, node: Any) -> int:
        """The id of the scope a lookup from `node` starts in."""
        scope = self.lang.enclosing(node)
        return self._scope(self.root if scope is None else scope)

    def find(self, name: str, *, bindings_only: bool) -> None:
        lang, source, size = self.lang, self.source, len(name.encode())
        for b0 in word_starts(source, name, self.grammar):
            b1 = b0 + size
            node = self.root.descendant_for_byte_range(b0, b1)
            if node.type in lang.IDENT_TYPES and (node.start_byte, node.end_byte) == (b0, b1):
                self._token(node, name, bindings_only=bindings_only)
            elif not bindings_only:
                role, call_name, spec = lang.literal(node, name, source)
                self.raws.append(
                    _Raw(b0, b1, name, role, self._scope_of(node), call_name=call_name, spec=spec)
                )

    def _token(self, node: Any, name: str, *, bindings_only: bool) -> None:
        lang = self.lang
        role, kind = lang.role(node)
        if bindings_only and kind is None:
            return
        raw = _Raw(node.start_byte, node.end_byte, name, role, self._scope_of(node), kind)
        raw.call = lang.is_call(node, role)
        if kind is not None:
            raw.binding = lang.binding(node, kind, self.source)
        elif role in ("member", "kwarg"):
            raw.receiver, raw.root = lang.receiver(node, role, self.source)
        elif role == "import_spec":
            raw.spec = lang.import_spec(node, self.source)
        elif how := lang.redirect(node):
            self.redirects[(raw.scope, name)] = how
        self.raws.append(raw)

    def facts(self, path: str, blob: str, names: tuple[str, ...]) -> FileFacts:
        raws = sorted(self.raws, key=lambda r: r.b0)
        decl_at = {r.b0: i for i, r in enumerate(raws) if r.kind is not None}
        scopes = tuple(
            self._scope_row(i, node, parent, decl_at)
            for i, (node, parent) in enumerate(self._scopes)
        )
        binds = self._bindings(raws, scopes)
        variables = tuple(
            _variable(i, key, raws, idx) for i, (key, idx) in enumerate(binds.items())
        )
        var_of = {key: v.id for key, v in zip(binds, variables, strict=True)}
        var_at = {i: v.id for v in variables for i in v.decls}

        def find(scope: int, name: str, before: int) -> int:
            idx = binds.get((scope, name))
            if idx is None or 0 <= before <= raws[idx[0]].b0:
                return -1
            return var_of[(scope, name)]

        def redirected(scope: int, name: str) -> str:
            return self.redirects.get((scope, name), "")

        def resolve(name: str, scope: int, at: int) -> int:
            return self.lang.resolve(name, chain(scopes, scope), find, redirected, at)

        newlines = [m.start() for m in re.finditer(b"\n", self.source)]
        occs = tuple(_occ(r, i, var_at, resolve, newlines) for i, r in enumerate(raws))
        return FileFacts(
            path=path,
            blob=blob,
            grammar=self.grammar,
            names=names,
            status="ok",
            has_error=self.root.has_error,
            scopes=scopes,
            variables=variables,
            occs=occs,
            star_specs=self.lang.star_specs(self.root, self.source),
            line_text=_line_text(self.source, newlines, sorted({o.line for o in occs})),
        )

    def _scope_row(self, i: int, node: Any, parent: int, decl_at: Mapping[int, int]) -> Scope:
        owner, receiver, arrow, dynamic, bases = self.lang.scope_info(node, self.source)
        return Scope(
            id=i,
            kind=self.lang.SCOPE_KINDS[node.type],
            parent=parent,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            line=node.start_point[0] + 1,
            owner="" if owner is None else _text(self.source, owner),
            owner_decl=-1 if owner is None else decl_at.get(owner.start_byte, -1),
            receiver=receiver,
            arrow=arrow,
            dynamic=dynamic,
            bases=bases,
        )

    def _bindings(
        self, raws: list[_Raw], scopes: tuple[Scope, ...]
    ) -> dict[tuple[int, str], list[int]]:
        """(binding scope, name) -> the indexes of its binding tokens, in source order.
        A walrus binds outside its comprehensions; `global` moves a binding to the
        module, `nonlocal` to the nearest enclosing function that binds the name."""
        binds: dict[tuple[int, str], list[int]] = {}
        for i, r in enumerate(raws):
            if r.kind is None:
                continue
            s = r.scope
            while r.kind == "walrus" and scopes[s].kind == "comprehension":
                s = scopes[s].parent
            if self.redirects.get((s, r.name)) == "global":
                s = 0
            binds.setdefault((s, r.name), []).append(i)
        for s, name in [k for k in binds if self.redirects.get(k) == "nonlocal"]:
            outer = next(
                (
                    p.id
                    for p in chain(scopes, scopes[s].parent)
                    if p.kind == "function"
                    and (p.id, name) in binds
                    and not self.redirects.get((p.id, name))
                ),
                None,
            )
            if outer is not None:
                binds[(outer, name)] = sorted(binds[(outer, name)] + binds.pop((s, name)))
        return dict(sorted(binds.items(), key=lambda kv: kv[1][0]))


def _variable(i: int, key: tuple[int, str], raws: Sequence[_Raw], idx: list[int]) -> Variable:
    found = [raws[j] for j in idx]

    def first(n: int) -> str:
        return next((str(r.binding[n]) for r in found if r.binding[n]), "")

    return Variable(
        id=i,
        name=key[1],
        scope=key[0],
        kinds=tuple(dict.fromkeys(r.kind for r in found if r.kind is not None)),
        decls=tuple(idx),
        module_spec=first(0),
        imported=first(1),
        value_type=first(2),
        dynamic_module=any(r.binding[3] for r in found),
        type_only=False,
        value_only=False,
        fixture_name=first(4),
    )


def _occ(
    r: _Raw,
    i: int,
    var_at: Mapping[int, int],
    resolve: Callable[[str, int, int], int],
    newlines: list[int],
) -> Occ:
    line = bisect.bisect_right(newlines, r.b0) + 1
    col = r.b0 - (newlines[line - 2] + 1 if line > 1 else 0)
    if r.kind is not None:
        var = var_at[i]
    else:
        var = resolve(r.name, r.scope, r.b0) if r.role in RESOLVED else -1
    root = r.root if r.role == "member" and r.root not in RECEIVER_WORDS else ""
    return Occ(
        line=line,
        col=col,
        end_col=col + r.b1 - r.b0,
        name=r.name,
        role=r.role,
        scope=r.scope,
        var=var,
        receiver=r.receiver,
        receiver_var=resolve(root, r.scope, r.b0) if root else -1,
        call=r.call,
        call_name=r.call_name,
        spec=r.spec,
    )


def _line_text(source: bytes, newlines: list[int], lines: list[int]) -> tuple[tuple[int, str], ...]:
    out = []
    for line in lines:
        start = newlines[line - 2] + 1 if line > 1 else 0
        end = newlines[line - 1] if line <= len(newlines) else len(source)
        text = source[start:end].strip()
        if len(text) > LINE_TEXT_BYTES:  # cut at a character boundary
            out.append((line, text[:LINE_TEXT_BYTES].decode("utf-8", "ignore") + "…"))
        else:
            out.append((line, text.decode("utf-8", "replace")))
    return tuple(out)


def _text(source: bytes, node: Any) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def chain(scopes: Sequence[Scope], scope: int) -> list[Scope]:
    """`scope` and the scopes enclosing it, innermost first."""
    out = []
    while scope >= 0:
        out.append(scopes[scope])
        scope = scopes[scope].parent
    return out


def method_of(ff: FileFacts, o: Occ) -> Scope | None:
    """The method whose receiver `o`'s receiver is (`self.x` in a method taking `self`):
    Python's `self` passes through the functions nested in the method, and JS `this`
    through arrow functions only."""
    for s in chain(ff.scopes, o.scope):
        if s.receiver:
            return s if s.receiver == o.receiver else None
        if o.receiver == "this" and s.kind == "function" and not s.arrow:
            return None
    return None


def variables_by_scope(ff: FileFacts) -> dict[tuple[int, str], tuple[Variable, ...]]:
    """(scope, name) -> the variables bound there: TypeScript keeps a type and a value
    of one name apart, Python never more than one."""
    out: dict[tuple[int, str], tuple[Variable, ...]] = {}
    for v in ff.variables:
        out[(v.scope, v.name)] = (*out.get((v.scope, v.name), ()), v)
    return out

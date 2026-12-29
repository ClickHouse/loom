"""Find a Python validator and the caller that returns the original spelling."""

from __future__ import annotations

import ast
import re
import string
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import module_import
from loom.file_links import Link
from loom.file_local_calls import _dynamic_receivers, _functions, _mutations, _writes, source_tree
from loom.file_lookups import _assigned, _body, _params
from loom.file_passage_links import Links, _span
from loom.file_passage_terms import Document, _base
from loom.file_selection import _locations, _ordered_anchors
from loom.file_subjects import _module_path, _scope
from loom.file_validators import _bindings, _name, _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_passages import Match

_Digest = Callable[[str], bytes]
_REPORT = re.compile(
    r"\b(?i:accepts?|keeps?|preserves?|retains?) ([A-Za-z0-9][A-Za-z0-9_.-]{1,62}[A-Za-z0-9])"
    r"(?i:(?: as (?:written|entered|given))?,? (?:but |and )?rejects?) \1([_-])$"
)
_RULE = re.compile(r"\b(?:rules?|grammar|patterns?|syntax)\b")
_REJECT = re.compile(r"\b(?:rejects?|forbids?|disallows?|invalid)\b")
_FEATURE = r"(?:case|capitalization|punctuation|spelling)"
_PRESERVE = re.compile(
    r"(?:why|how|where) does (?:(?:an?|the|this|our) )?(?:[a-z-]+ ){1,2}"
    r"(?:keep|preserve|retain) (?:its |the |their )?(?:original )?"
    rf"{_FEATURE}(?: and {_FEATURE})?"
)
_NAMESPACES = {"globals", "locals", "vars", "exec", "eval", "__globals__", "f_globals", "f_locals"}
_HOOKS = {"__new__", "__getattribute__", "__getattr__", "__setattr__"}


class Site(NamedTuple):
    rule: str
    caller: str
    edge: int
    middle: int

    def supports(self, word: str, mark: str) -> bool:
        return bool(
            self.edge & (1 << ord(word[0]))
            and self.edge & (1 << ord(word[-1]))
            and all(self.middle & (1 << ord(c)) for c in word[1:-1] + mark)
            and not self.edge & (1 << ord(mark))
        )


def reported(report: str) -> bool:
    """The report gives an accepted spelling and the rejected one."""
    return _REPORT.search(report) is not None


def select(
    actions: tuple[str, str, str], sites: tuple[Site, ...], ranked: list[Match]
) -> tuple[str, ...] | None:
    """Only the reported trailing separator can distinguish the two examples."""
    report, left, right = actions
    observed = _REPORT.search(report)
    if not observed or not ranked or _ordered_anchors(report[: observed.start()]):
        return None
    word, mark = observed.groups()
    reverse = bool(_RULE.search(right.lower()))
    rule, use = (right.lower(), left.lower()) if reverse else (left.lower(), right.lower())
    if (
        not _RULE.search(rule)
        or _RULE.search(use)
        or not _REJECT.search(rule)
        or _REJECT.search(report[: observed.start()].lower())
        or re.search(r"\b(?:accepts?|allows?|leading|and)\b", rule)
        or re.search(
            r"\b(?:if|cannot|not|never|without|only|or|different|another|other|before|after|"
            r"fail(?:s|ed|ing|ure)?|loss|lost|loses?|losing|unable|no|to)\b",
            " ".join(actions),
            re.I,
        )
        or not _PRESERVE.fullmatch(use)
    ):
        return None
    ending = re.search(r"\b(?:trailing|last|final|ending) (underscores?|hyphens?|dashes?)\b", rule)
    if not ending or (ending[1].startswith("underscore") != (mark == "_")):
        return ()
    matches = [s for s in sites if s.supports(word, mark)]
    # Many strings fit one character class. The caller needs an independent lead.
    if (
        len(matches) != 1
        or ranked[0].path != matches[0].caller
        or not ranked[0].local
        or len(ranked) > 1
        and ranked[0].score <= ranked[1].score
    ):
        return ()
    paths = (matches[0].rule, matches[0].caller)
    return _locations(left + " and " + right, paths[::-1] if reverse else paths)


def _mask(chars: str, insensitive: bool) -> int:
    letters = (
        chars.replace("a-z", string.ascii_lowercase)
        .replace("A-Z", string.ascii_uppercase)
        .replace("0-9", string.digits)
    )
    if letters.count("-") > 1 or "-" in letters.strip("-"):
        return 0
    if insensitive:
        letters = letters.lower() + letters.upper()
    return sum(1 << ord(c) for c in set(letters))


def _classes(expr: ast.expr) -> tuple[int, int] | None:
    """Read literal classes as data. Never run a pattern supplied by a checkout."""
    match expr:
        case ast.Call(
            ast.Attribute(ast.Name("re"), "compile"), [ast.Constant(str(text)), *flags], []
        ) if len(flags) <= 1:
            pass
        case _:
            return None
    insensitive = False
    while flags:
        match flags.pop():
            case ast.BinOp(left, ast.BitOr(), right):
                flags.extend((left, right))
            case ast.Attribute(ast.Name("re"), "IGNORECASE"):
                insensitive = True
            case ast.Attribute(ast.Name("re"), "ASCII"):
                pass
            case _:
                return None
    # A single edge character, or two edges around a repeated middle class.
    parts = re.fullmatch(
        r"\[([a-zA-Z0-9._-]{1,32})\]\|\[\1\]\[([a-zA-Z0-9._-]{1,32})\]\*\[\1\]", text
    )
    if not parts:
        return None
    edge, middle = (_mask(chars, insensitive) for chars in parts.groups())
    return (edge, middle) if edge and edge & middle == edge else None


def _namespace(tree: ast.Module) -> bool:
    """A namespace can escape through an alias before any visible store."""
    return any(
        isinstance(n, ast.Name)
        and n.id in _NAMESPACES
        or isinstance(n, ast.Attribute)
        and n.attr in _NAMESPACES
        or isinstance(n, ast.alias)
        and n.name in _NAMESPACES
        or isinstance(n, ast.Constant)
        and (n.value in _NAMESPACES or n.value == "__dict__")
        for n in ast.walk(tree)
    )


class _Page:
    """Temporary declarations in one checked Python module."""

    def __init__(self, path: str, tree: ast.Module, rows: Mapping[str, _Declaration]):
        self.path = path
        self.tree = tree
        self.names = _bindings(tree, namespace_only=True)
        self.names.update(_scope(tree).redirected)
        module = path[:-3].replace("/", ".")
        self.classes = {
            cls.name: cls
            for cls in tree.body
            if isinstance(cls, ast.ClassDef)
            and self.names[cls.name] == 1
            and not cls.decorator_list
            and not cls.keywords
            and (row := rows.get(module + "::" + cls.name))
            and (row.kind, row.path, row.start, row.end)
            == ("class", path, cls.lineno, cls.end_lineno)
        }
        self.members = {name: _bindings(cls) for name, cls in self.classes.items()}
        self.functions = {
            row.qualified.partition("::")[2]: (row, fn)
            for row, fn in _functions(path, tree, rows)
            if not fn.decorator_list
            and not any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn))
        }
        changes = list(_mutations(tree))
        local = self._caches() if any(key == "*" for _, key in changes) else {}
        self.changed = {local.get(obj, key) if obj else key for obj, key in changes}
        if _namespace(tree):
            self.changed.add("*")
        self.values = {name: value for name, value in map(_assigned, tree.body) if name and value}

    def owns(self, name: str) -> bool:
        return (
            not self.names["*"] and self.names[name] == 1 and self.changed.isdisjoint(("*", name))
        )

    def _caches(self) -> dict[ast.expr, str]:
        """Scope a descriptor's nonescaping dictionary writes to its typed instance."""
        local: dict[ast.expr, str] = {}
        for method, (_, fn) in self.functions.items():
            if not method.endswith("::__get__") or len(_params(fn)) != 3:
                continue
            owner = _name(fn.args.args[1].annotation)
            if (
                owner in self.classes
                and not self.classes[owner].bases
                and not self.members[owner]["__getattribute__"]
                and method != owner + "::__get__"
            ):
                for ref in _dynamic_receivers(fn, method=True):
                    local[ref] = owner
        return local

    def member(self, owner: str, name: str) -> bool:
        if not owner:
            return self.owns(name)
        members = self.members.get(owner)
        return bool(
            members
            and self.owns(owner)
            and name not in self.changed
            and members[name] == 1
            and _HOOKS.isdisjoint(members)
            and self._plain_base(self.classes[owner].bases)
        )

    def _plain_base(self, bases: list[ast.expr]) -> bool:
        """An unchecked base can install a different method on the instance."""
        if not bases:
            return True
        match bases:
            case [ast.Subscript(base, ast.Name(var))] if self.owns(var):
                bound = self.values.get(var)
            case _:
                return False
        match bound:
            case ast.Call(
                factory,
                [ast.Constant(str(name))],
                [] | [ast.keyword("covariant" | "contravariant", ast.Constant(True))],
            ) if name == var:
                return _typing(base, "Generic", self) and _typing(factory, "TypeVar", self)
        return False


def _original(fn: ast.FunctionDef) -> tuple[str, str, str, int] | None:
    """A successful check must return the argument, discarding the callee's result."""
    args = _params(fn)
    if not args or len(args) > 2 or (len(args) == 2 and args[0] != "self"):
        return None
    raw = args[-1]
    steps = _body(fn)
    match steps[:1]:
        case [ast.If(ast.UnaryOp(ast.Not(), ast.Name(test)), [ast.Raise()], [])] if test == raw:
            steps = steps[1:]
    match steps:
        case [
            ast.Try(
                [ast.Expr(ast.Call() as call)],
                [ast.ExceptHandler(_, _, [ast.Raise()])],
                [ast.Return(ast.Name(result))],
                [],
            )
        ]:
            pass
        case [ast.Expr(ast.Call() as call), ast.Return(ast.Name(result))]:
            pass
        case _:
            return None
    match call:
        case ast.Call(
            ast.Attribute(ast.Name(module), method),
            [ast.Name(arg)],
            [ast.keyword(str(flag), ast.Constant(True))],
        ):
            if raw == result == arg and not _bindings(fn)[module]:
                return module, method, flag, call.lineno
    return None


def _string(expr: ast.expr | None, values: set[str]) -> bool:
    """Only known string values and non-expanding literal replacements."""
    while isinstance(expr, ast.Call) and not expr.keywords:
        match expr.func, expr.args:
            case ast.Attribute(base, "lower" | "upper" | "casefold" | "strip"), []:
                expr = base
            case ast.Attribute(base, "replace"), [
                ast.Constant(str(old)),
                ast.Constant(str(new)),
            ] if 0 < len(old) <= 64 and len(new) <= len(old):
                expr = base
            case _:
                return False
    return _name(expr) in values


def _shrinks(stmt: ast.stmt, values: set[str]) -> bool:
    """Each iteration must remove at least one character from the tested string."""
    match stmt:
        case ast.While(
            ast.Compare(ast.Constant(str(needle)), [ast.In()], [ast.Name(name)]),
            [ast.Assign([ast.Name(dst)], call)],
            [],
        ) if name == dst and name in values:
            match call:
                case ast.Call(
                    ast.Attribute(ast.Name(src), "replace"),
                    [ast.Constant(str(old)), ast.Constant(str(new))],
                    [],
                ):
                    return src == name and old == needle and len(new) < len(old) <= 64
    return False


def _typing(func: ast.expr, symbol: str, target: _Page, local: Counter[str] | None = None) -> bool:
    for stmt in target.tree.body:
        match func, stmt:
            case ast.Name(name), ast.ImportFrom("typing", names, 0):
                imported = any(a.name == symbol and (a.asname or a.name) == name for a in names)
            case ast.Attribute(ast.Name(name), member), ast.Import(names) if member == symbol:
                imported = any(a.name == "typing" and (a.asname or a.name) == name for a in names)
            case _:
                continue
        if imported:
            return target.owns(name) and (local is None or not local[name])
    return False


def _safe_return(steps: list[ast.stmt], raw: str, target: _Page, local: Counter[str]) -> bool:
    if not 1 <= len(steps) <= 8 or not isinstance(steps[-1], ast.Return):
        return False
    values = {raw}
    for stmt in steps[:-1]:
        match stmt:
            case ast.Assign([ast.Name(name)], expr) if _string(expr, values):
                values.add(name)
            case _:
                if not _shrinks(stmt, values):
                    return False
    result = steps[-1].value
    match result:
        case ast.Call(func, [ast.Constant(str()), value], []) if _typing(
            func, "cast", target, local
        ):
            result = value
    return _string(result, values)


def _checked(fn: ast.FunctionDef, flag: str, target: _Page) -> tuple[int, int] | None:
    args = fn.args
    if (
        args.vararg
        or args.kwarg
        or args.posonlyargs
        or len(args.args) != 1
        or [a.arg for a in args.kwonlyargs] != [flag]
    ):
        return None
    match _body(fn):
        case [
            ast.If(
                ast.BoolOp(ast.And(), [ast.Name(enabled), ast.UnaryOp(ast.Not(), test)]),
                [ast.Raise()],
                [],
            ),
            *tail,
        ] if enabled == flag:
            pass
        case _:
            return None
    match test:
        case ast.Call(ast.Attribute(ast.Name(pattern), "fullmatch"), [ast.Name(value)], []) if (
            value == args.args[0].arg
        ):
            if (
                target.owns(pattern)
                and not (local := _bindings(fn))[pattern]
                and _safe_return(tail, value, target, local)
                and (expr := target.values.get(pattern))
            ):
                return _classes(expr)
    return None


def _uses(
    caller: _Page,
    target: _Page,
    sources: Mapping[str, str],
    calls: set[tuple[bytes, tuple[int, int]]],
    digest: _Digest,
) -> Iterator[Site | None]:
    if (
        not target.owns("re")
        or "compile" in target.changed
        or not any(
            isinstance(n, ast.Import) and any(a.name == "re" and not a.asname for a in n.names)
            for n in target.tree.body
        )
    ):
        return
    for row, fn in caller.functions.values():
        original = _original(fn)
        if not original:
            continue
        module, name, flag, line = original
        owner = row.qualified.partition("::")[2].rpartition("::")[0]
        if (
            (digest(name), _span(line, line)) in calls
            and caller.owns(module)
            and target.owns(name)
            and name not in caller.changed
            and (helper := target.functions.get(name))
            and module_import(caller.tree, Link(row, helper[0], "calls"), sources) == module
        ):
            classes = _checked(helper[1], flag, target) if caller.member(owner, fn.name) else None
            yield Site(target.path, caller.path, *classes) if classes else None


def _exposed(
    caller: _Page,
    target: _Page,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    writes: dict[str, set[str]],
) -> bool:
    """The caller, validator or another module can change a binding."""
    pages = (caller, target)
    modules = {page.path.rpartition("/")[2][:-3] for page in pages}
    dependencies = _HOOKS | {
        "*",
        "__dict__",
        "__class__",
        "__bases__",
        "__code__",
        "__init__",
        "compile",
        "ASCII",
        "IGNORECASE",
        "cast",
        "Generic",
        "TypeVar",
    }
    names = dependencies.copy()
    for page, other in ((caller, target), (target, caller)):
        # A participant can overwrite the other module's bindings just as a sibling can.
        protected = page.names.keys() | {fn.name for _, fn in page.functions.values()}
        if other.changed & (protected | dependencies):
            return True
        names.update(protected)
    for path, source in sources.items():
        if path in (caller.path, target.path) or not any(
            mod in source for mod in modules | {"import typing", "import re", "cast", "sys.modules"}
        ):
            continue
        if path not in writes:
            tree = source_tree(path, sources, trees)
            writes[path] = {"*"} if _namespace(tree) else _writes(tree)
        if names & writes[path]:
            return True
    return False


def _near(doc: Document, term: bytes, span: tuple[int, int]) -> bool:
    """Cheap nomination only. Inspect the posted term around the linked declaration or call."""
    ends = doc.layout.ends
    positions = doc.positions.get(term, ())
    start, stop = span
    if not positions or start >= len(ends):
        return False
    i = bisect_left(positions, ends[start - 1] if start else 0)
    return i < len(positions) and positions[i] < ends[min(stop, len(ends) - 1)]


def _candidates(
    sources: Mapping[str, str], docs: tuple[Document, ...], links: Links, digest: _Digest
) -> dict[tuple[str, str], set[tuple[bytes, tuple[int, int]]]]:
    # Check existing postings before opening any syntax tree. Comments and
    # unrelated uses can nominate a pair, but cannot establish either rule.
    compile_key, full, enabled = (digest(_base(word)) for word in ("compile", "fullmatch", "true"))
    indexed = {doc.path: doc for doc in docs}
    rules = {doc.path for doc in docs if compile_key in doc.positions}
    if not rules:
        return {}
    candidates: dict[tuple[str, str], set[tuple[bytes, tuple[int, int]]]] = {}
    for pair, group in links.items():
        if (
            rules.isdisjoint(pair)
            or _package(pair[0]) != _package(pair[1])
            or _package(pair[0]) not in sources
        ):
            continue
        for link in group:
            if link.kind not in ("named", "typed"):
                continue
            a, b, call, decl = (
                (link.a, link.b, link.left[0], link.right[0])
                if link.from_left
                else (link.b, link.a, link.right[0], link.left[0])
            )
            if b in rules and _near(indexed[b], full, decl) and _near(indexed[a], enabled, call):
                candidates.setdefault((a, b), set()).add((link.symbol, call))
    return candidates


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    docs: tuple[Document, ...],
    links: Links,
    digest: _Digest,
) -> tuple[Site, ...]:
    """Only existing passage links can nominate a checked sibling."""
    if (
        not links
        or any(
            p.removeprefix("src/") in {"typing.py", "typing/__init__.py", "re.py", "re/__init__.py"}
            for p in sources
        )
        or not 3 <= len(sources) <= 64
        or sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024
    ):
        return ()
    candidates = _candidates(sources, docs, links, digest)
    if not candidates or len(candidates) > 16:
        return ()
    if sum(map(len, catalog._owners.values())) > 4096:
        return ()
    participants = {path for pair in candidates for path in pair}
    rows = [row for group in catalog._owners.values() for row in group if row.path in participants]
    counts = Counter(row.qualified for row in rows)
    verified = {r.qualified: r for r in rows if counts[r.qualified] == 1 and r.tier == "treesitter"}
    paths = set(sources)
    pages: dict[str, _Page] = {}
    writes: dict[str, set[str]] = {}
    found: list[Site] = []
    checks = 0
    for (a, b), calls in candidates.items():
        if not _module_path(a, paths) or not _module_path(b, paths):
            return ()
        try:
            for path in a, b, _package(a):
                if path not in pages:
                    pages[path] = _Page(path, source_tree(path, sources, trees), verified)
            package = pages[_package(a)]
            if package.changed or any(
                package.names[n] for n in ("*", "__getattr__", b.rpartition("/")[2][:-3])
            ):
                continue
            for site in _uses(pages[a], pages[b], sources, calls, digest):
                # Failed validators count against the same budget as successful ones.
                checks += 1
                if checks > 16:
                    return ()
                if site:
                    if _exposed(pages[a], pages[b], sources, trees, writes):
                        return ()
                    found.append(site)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return ()
    return tuple(found)

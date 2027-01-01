"""Find a validation failure and the code supplying its rejected input."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.factory_member import _imports, _wildcard
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _source_mention, is_generated_file
from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.extract.py_member_reads import _binding_nodes
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import QUESTION_STOPWORDS
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit

_MAX_CANDIDATES = 6  # not a setting: bound the search for a single unambiguous raise
_MAX_PIECES = 4  # not a setting: keep the same definition limit as the search window
_EXITS = (ast.Return, ast.Raise, ast.Break, ast.Continue)
_FAILURE = re.compile(r"\b(?:exceptions?|errors?|raises?|raised)\b", re.I)


def _production(unit: CodeUnit, *, methods: bool = False) -> bool:
    return (
        unit.path.endswith(".py")
        and unit.symbol.partition("::")[0] == module_scope(unit.path)
        and (methods or unit.symbol.partition("::")[2].isidentifier())
        and _source_mention(unit.path)
        and not is_vendored(unit.path)
    )


def _ranked(u: CodeUnit) -> bool:
    return 0 < u.vector_rank <= _POOL_KEEP or 0 < u.lexical_rank <= _POOL_KEEP


def _lines(u: CodeUnit) -> list[str]:
    if (
        u.elided
        or u.namespace
        or u.granularity != "unit"
        or u.start_line < 1
        or len(u.body) > MAX_BODY_CHARS
    ):
        return []
    row = dict(content=u.body, start_line=u.start_line, end_line=u.end_line, kind=u.kind)
    return retained_source_lines(row) or []


def _function(unit: CodeUnit, duplicates: list[CodeUnit]) -> ast.FunctionDef | None:
    parts = [u for u in duplicates if u.symbol == unit.symbol and u.path == unit.path]
    if len(parts) >= _MAX_PIECES:
        return None
    name = bare_name(unit.symbol)
    lines: list[str] = []
    end = 0
    for piece in sorted([unit, *parts], key=lambda u: u.start_line):
        if piece.kind != "function" or not (source := _lines(piece)):
            return None
        if lines:
            marker, _, body = piece.body.partition("\n")
            headers = (prefix + lines[0].strip()[:160] for prefix in continuation_prefixes())
            if (
                piece.start_line != end + 1
                or not lines[-1].endswith("\n")
                or marker not in headers
                or body != "".join(source)
            ):
                return None
        elif piece.body.startswith(continuation_prefixes()):
            return None
        lines.extend(source)
        end = piece.end_line
    fn = python_function("".join(lines))
    if not isinstance(fn, ast.FunctionDef) or fn.name != name:
        return None
    method = unit.symbol.count("::") == 2
    return None if fn.decorator_list or bool(fn.col_offset) != method else fn


def _subject(query: str) -> tuple[str, str] | None:
    if "?" not in query or not _FAILURE.search(query) or "```" in query or "~~~" in query:
        return None
    # The answer helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers, called_names
    from server.code.app.search import function_question as question

    names, _ = spelled_names(query, _MAX_NAMES + 1)
    targets = [name for name in names if len(name) > 1]
    if len(names) > _MAX_NAMES or len(targets) != 1 or len(targets[0]) != 2:
        return None
    owner, api = targets[0]
    rest = query.replace(f"{owner}.{api}", "it")
    if (
        not any(_FAILURE.search(part) for part in re.split(r"(?<=[.?!])\s+", rest) if "?" in part)
        or f"{owner}.{api}" not in query
        or called_names(query) - {api}
        or not question._implementation_request(query)
        or question._LOOKUP.search(rest)
        or question._LOCATION.search(rest)
        or question._OTHER_SUBJECT.search(rest)
        or re.search(r"\b(?:helpers?|wraps?|forwards?)\b", rest, re.I)
        or question._asks_for_its_callers(rest)
        or asks_for_named_callers(query, api)
    ):
        return None
    return owner, api


def _raises(stmt: ast.AST, name: str) -> bool:
    if not isinstance(stmt, ast.Raise):
        return False
    exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
    return isinstance(exc, ast.Name) and exc.id == name


def _reraises(stmt: ast.stmt, error: str, handler: ast.ExceptHandler | None = None) -> bool:
    if not isinstance(stmt, ast.Raise):
        return False
    return (
        stmt.exc is None
        or _raises(stmt, error)
        or (
            handler is not None
            and isinstance(stmt.exc, ast.Name)
            and stmt.exc.id == handler.name
            and binding_counts(ast.walk(handler))[stmt.exc.id] == 1
        )
    )


def _can_propagate(nodes: list[ast.AST], error: str, base: str) -> bool:
    caught = {error, base, "Exception", "BaseException"}
    for node in nodes:
        if isinstance(node, ast.Try | ast.TryStar) and any(
            isinstance(s, _EXITS) and not _reraises(s, error) for s in node.finalbody
        ):
            return False
        if isinstance(node, ast.ExceptHandler) and (
            node.type is None
            or any(
                (isinstance(n, ast.Name) and n.id in caught)
                or (isinstance(n, ast.Attribute) and n.attr in caught)
                for n in ast.walk(node.type)
            )
        ):
            if not _reraises(node.body[-1], error, node):
                return False
    return True


def _calls(fn: ast.FunctionDef, error: str, base: str) -> set[str]:
    """A decorator can call a local wrapper or return it for the caller to apply."""
    bound = binding_counts(ast.walk(fn))
    local = {s.name: s for s in fn.body if isinstance(s, ast.FunctionDef) and not s.decorator_list}
    calls = set()
    pending = [fn]
    for scope in pending:
        body = []
        for stmt in scope.body:
            if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                body.append(stmt)
            if isinstance(stmt, _EXITS):
                break
        nodes = _binding_nodes(ast.Module(body=body, type_ignores=[]))
        if not _can_propagate(nodes, error, base):
            return set()
        for node in nodes:
            match node:
                case ast.Call(func=ast.Name(id=name)) | ast.Return(value=ast.Name(id=name)):
                    if not bound[name] and isinstance(node, ast.Call):
                        calls.add(name)
                    elif name in local and bound[name] == 1 and local[name].lineno < node.lineno:
                        pending.append(local.pop(name))
                case ast.Call(
                    func=ast.Attribute(value=ast.Call(func=ast.Name(id=owner)), attr=method)
                ) if not bound[owner]:
                    calls.add(f"{owner}::{method}")
    return calls


def _reads(expr: ast.AST, terms: set[str]) -> set[tuple[str, str]]:
    bound = binding_counts(ast.walk(expr))
    return {
        (n.value.id, n.attr)
        for n in ast.walk(expr)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and not bound[n.value.id]
        and n.attr.casefold() in terms
    }


def _site(
    fn: ast.FunctionDef, error: str, base: str, terms: set[str], visible: int
) -> tuple[ast.stmt | None, str, str] | None:
    """A checked attribute occurs in the raise itself or in the preceding default."""
    nodes = _binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    if not _can_propagate(nodes, error, base):
        return None
    matches = []
    for body in [fn.body, *(b.body for b in nodes if isinstance(b, ast.For | ast.If))]:
        for i, check in enumerate(body):
            if isinstance(check, _EXITS):
                break
            if not isinstance(check, ast.If) or not _raises(raised := check.body[-1], error):
                continue
            if any(isinstance(s, _EXITS) for s in check.body[:-1]):
                continue
            fields = _reads(check.test, terms)
            if not raised.end_lineno or raised.end_lineno > visible or len(fields) != 1:
                continue
            obj, field = fields.pop()
            previous = body[i - 1] if i else None
            default = None
            match previous:
                case ast.If(
                    test=ast.Compare(
                        left=ast.Attribute(value=ast.Name(id=receiver), attr=key),
                        ops=[ast.Is()],
                        comparators=[ast.Constant(value=None)],
                    ),
                    body=[stmt],
                    orelse=[],
                ) if receiver == obj and key == field:
                    default = stmt
            if default or (obj, field) in _reads(raised, terms):
                matches.append((default, obj, field))
    return matches[0] if len(matches) == 1 else None


def _module_chunk(unit: CodeUnit) -> ast.Module | None:
    if not (lines := _lines(unit)):
        return None
    # A chunk can start in the preceding import list.
    if lines[0].startswith((" ", "\t")) and lines[0].strip():
        for i, line in enumerate(lines):
            if line.rstrip() == ")":
                lines = lines[i + 1 :]
                break
            if not line.strip().removesuffix(",").isidentifier():
                return None
    try:
        return ast.parse("".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None


def _binding(
    ranked: list[CodeUnit], path: str, name: str, module: str = "", *, after: int | None = None
) -> bool:
    """Require a direct import or setter, or check for a replacement after a definition."""
    symbol = f"{module_scope(path)}::{name}"
    chunks = []
    for unit in ranked:
        if unit.path != path or (after is not None and unit.end_line <= after):
            continue
        if unit.symbol == symbol:
            return False
        if unit.kind not in {"file_header", "other"}:
            continue
        if _wildcard(unit):
            return False
        if name in unit.body:
            chunks.append(unit)
    if len(chunks) > _MAX_CANDIDATES or (after is None and len(chunks) != 1):
        return False
    body = [stmt for u in chunks if (chunk := _module_chunk(u)) for stmt in chunk.body]
    tree = ast.Module(body=body, type_ignores=[])
    counts = binding_counts(_binding_nodes(tree))
    if after is not None:
        if not counts[name]:
            return True
        if not module:
            return False
    if counts[name] != 1:
        return False
    for stmt in tree.body:
        match stmt:
            case ast.ImportFrom(level=1, module=source, names=imports) if (
                module and source == module
            ):
                return any(a.name == name and not a.asname for a in imports)
            case ast.Assign(
                targets=[ast.Name(id=local)],
                value=ast.Attribute(value=ast.Name(id="object"), attr="__setattr__"),
            ) if not module and local == name:
                return not counts["object"]
    return False


def _retained(ranked: list[CodeUnit], unit: CodeUnit) -> bool:
    name, _, method = unit.symbol.partition("::")[2].partition("::")
    end = unit.end_line
    if method:
        owner = unit.symbol.rpartition("::")[0]
        for cls in ranked:
            if cls.path != unit.path or cls.symbol != owner:
                continue
            if (
                cls.kind != "class_skeleton"
                or not cls.start_line <= unit.start_line <= cls.end_line
            ):
                return False
            end = cls.end_line
    return _binding(ranked, unit.path, name, after=end)


def _reaches(
    ranked: list[CodeUnit],
    duplicates: list[CodeUnit],
    entry: CodeUnit,
    public_fn: ast.FunctionDef,
    target: CodeUnit,
    error: str,
    base: str,
) -> bool:
    """Follow unique direct calls in the package, parsing only the callees we visit."""
    if entry is target:
        return True
    package = entry.path.rpartition("/")[0]
    definitions: dict[str, CodeUnit | None] = {bare_name(target.symbol): target}
    for row in ranked:
        if row is target or row.kind != "function" or row.path.rpartition("/")[0] != package:
            continue
        name = row.symbol.partition("::")[2].removesuffix("::__init__")
        definitions[name] = row if name not in definitions else None

    pending = [(entry, public_fn)]
    seen = {entry.symbol}
    remaining = _MAX_CANDIDATES
    for source, fn in pending:
        calls = _calls(fn, error, base)
        for name, unit in definitions.items():
            if name not in calls or not unit or unit.symbol in seen:
                continue
            if (
                not _production(unit, methods=True)
                or not _ranked(unit)
                or is_generated_file(unit.path)
            ):
                continue
            if not remaining:
                return False
            remaining -= 1
            owner = name.partition("::")[0]
            if source.path != unit.path and not _imports(ranked, source.path, unit.path, owner):
                continue
            if unit is target:
                return True
            seen.add(unit.symbol)
            if _retained(ranked, unit) and (child := _function(unit, duplicates)):
                pending.append((unit, child))
    return False


def _value(
    fn: ast.FunctionDef, obj: str, field: str, ranked: list[CodeUnit], path: str
) -> ast.expr | None:
    bound = set()
    bindings = binding_counts(ast.walk(fn))
    values = []
    if len(fn.body) > _MAX_CANDIDATES:
        return None
    for stmt in fn.body:
        match stmt:
            case ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.Assign(
                targets=[ast.Name(id=local)],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=setter), attr="__get__"),
                    args=[ast.Name(id=receiver)],
                    keywords=[],
                ),
            ) if receiver == obj and bindings[local] == 1 and not bindings[setter]:
                if _binding(ranked, path, setter):
                    bound.add(local)
                continue
            case ast.Expr(
                value=ast.Call(
                    func=ast.Name(id=call), args=[ast.Constant(value=key), value], keywords=[]
                )
            ) if call in bound:
                pass
            case ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="setattr"),
                    args=[ast.Name(id=receiver), ast.Constant(value=key), value],
                    keywords=[],
                )
            ) if receiver == obj and not bindings["setattr"]:
                if not _binding(ranked, path, "setattr", after=0):
                    return None
            case ast.Assign(
                targets=[ast.Attribute(value=ast.Name(id=receiver), attr=key)], value=value
            ) if receiver == obj:
                pass
            case _:
                return None
        if key == field:
            values.append(value)
    return values[0] if len(values) == 1 else None


def _one(ranked: list[CodeUnit], path: str, symbol: str) -> tuple[int, CodeUnit] | None:
    matches = [(i, u) for i, u in enumerate(ranked) if u.path == path and u.symbol == symbol]
    return matches[0] if len(matches) == 1 else None


def _helper(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], path: str, fn: ast.FunctionDef, name: str
) -> tuple[int, ast.FunctionDef, str] | None:
    if binding_counts(ast.walk(fn))[name]:
        return None
    symbol = f"{module_scope(path)}::{name}"
    if not (match := _one(ranked, path, symbol)):
        return None
    index, unit = match
    if (
        not _ranked(unit)
        or not _retained(ranked, unit)
        or unit.body.startswith(continuation_prefixes())
        or not (helper := _function(unit, duplicates))
        or (helper.end_lineno or 0) > unit.end_line - unit.start_line + 1
    ):
        return None
    match helper.args:
        case ast.arguments(posonlyargs=[], args=[arg], kwonlyargs=[], vararg=None, kwarg=None):
            if binding_counts(ast.walk(helper))[arg.arg] == 1:
                return index, helper, arg.arg
    return None


def _inputs(
    ranked: list[CodeUnit],
    duplicates: list[CodeUnit],
    path: str,
    fn: ast.FunctionDef,
    default: tuple[ast.stmt | None, str, str],
) -> tuple[int, ...]:
    stmt, obj, field = default
    selected: tuple[int, ...] = ()
    root = fn.name
    match stmt:
        case ast.Expr(
            value=ast.Call(func=ast.Name(id=name), args=[ast.Name(id=receiver)], keywords=[])
        ) if receiver == obj:
            if not (writer := _helper(ranked, duplicates, path, fn, name)):
                return ()
            i, fn, obj = writer
            value = _value(fn, obj, field, ranked, path)
            if value is None:
                return ()
            selected = (i,)
        case ast.Assign(
            targets=[ast.Attribute(value=ast.Name(id=receiver), attr=key)], value=value
        ) if receiver == obj and key == field:
            pass
        case _:
            return ()
    match value:
        case ast.Call(
            func=ast.Name(id=name), args=[ast.Attribute(value=ast.Name(id=receiver))], keywords=[]
        ) if receiver == obj and name != root:
            if conversion := _helper(ranked, duplicates, path, fn, name):
                index, convert, arg = conversion
                last = convert.body[-1]
                if isinstance(last, ast.Return) and any(
                    isinstance(n, ast.Name) and n.id == arg for n in ast.walk(last)
                ):
                    return *selected, index
    return selected


class FailureSource(NamedTuple):
    owner: str
    entry: int
    helpers: tuple[int, ...]


def select_failure(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> FailureSource | None:
    """Choose an explicit raise and up to two helpers already present in the ranking."""
    query = " ".join(query.split())
    if not ranked or not ranked[0].path.endswith(".py") or not (target := _subject(query)):
        return None
    visible = ranked[:_FIRST_PAGE]
    # Discarded module snippets can still hide the public function or validator.
    ranked = [*ranked, *(u for u in duplicates if u.kind in {"file_header", "other"})]
    owner, api = target
    words = (
        set(code_tokens(query))
        - QUESTION_STOPWORDS
        - set(code_tokens(f"{owner}.{api} error exception"))
    )
    public = []
    classes = []
    for i, unit in enumerate(ranked):
        if unit.kind not in {"class_skeleton", "function"}:
            continue
        name = bare_name(unit.symbol)
        if unit.kind == "function" and name == api and _production(unit):
            public.append((i, unit))
        if (
            unit.kind == "class_skeleton"
            and name.endswith(("Error", "Exception"))
            and len(words.intersection(code_tokens(name))) >= 2
            and _production(unit)
        ):
            classes.append((i, unit))
    if len(public) != 1 or len(classes) != 1:
        return None
    api_index, entry = public[0]
    error_index, cls = classes[0]
    package = entry.path.rpartition("/")[0]
    error = bare_name(cls.symbol)
    if (
        api_index >= _FIRST_PAGE
        or error_index >= _FIRST_PAGE * 2
        or entry.via != "both"
        or cls.via != "both"
        or cls.path.rpartition("/")[0] != package
        or is_generated_file(cls.path)
        or cls.namespace
        or cls.elided
        or cls.granularity != "unit"
        or len(cls.body) > MAX_BODY_CHARS
        or not (
            declaration := re.search(
                rf"^class {re.escape(error)}\((\w*(?:Error|Exception))\):", cls.body, re.M
            )
        )
        or any(u.symbol == cls.symbol for u in duplicates)
        or not (public_fn := _function(entry, duplicates))
        or not _retained(ranked, entry)
        or not _retained(ranked, cls)
    ):
        return None
    spelling = re.compile(rf"\b{re.escape(owner)}\.{re.escape(api)}\b")
    if owner not in module_scope(entry.path).split(".") and not any(
        u.path == entry.path and spelling.search("".join(_lines(u))) for u in visible
    ):
        return None
    initializer = f"{package}/__init__.py"
    if (
        owner == package.rpartition("/")[2]
        and initializer != entry.path
        and not _binding(ranked, initializer, api, bare_name(module_scope(entry.path)), after=0)
    ):
        return None
    # A competing raise can be in a continuation omitted from the page.
    candidates = {
        (u.path, u.symbol)
        for u in [*ranked, *duplicates]
        if u.kind == "function"
        and u.path.rpartition("/")[0] == package
        and error in u.body
        and "raise" in u.body
        and _production(u, methods=True)
    }
    if not candidates or len(candidates) > _MAX_CANDIDATES:
        return None
    found = []
    for path, symbol in candidates:
        if not (row := _one(ranked, path, symbol)):
            return None
        i, unit = row
        if not _production(unit):
            # An instance method can compete but cannot supply the group.
            method = python_function("".join(_lines(unit)))
            if (
                not method
                or any(_raises(node, error) for node in ast.walk(method))
                or any(u.path == path and u.symbol == symbol for u in duplicates)
            ):
                return None
            continue
        fn = _function(unit, duplicates)
        if not fn:
            return None
        if any(_raises(node, error) for node in ast.walk(fn)):
            found.append((i, unit, fn))
    if len(found) != 1:
        return None
    i, unit, fn = found[0]
    if (
        is_generated_file(unit.path)
        or not _retained(ranked, unit)
        or unit.via != "both"
        or not _ranked(unit)
        or (
            unit.path != cls.path
            and not _binding(ranked, unit.path, error, bare_name(module_scope(cls.path)))
        )
        or unit.body.startswith(continuation_prefixes())
        or binding_counts(ast.walk(fn))[error]
    ):
        return None
    # The attribute must add evidence beyond the words in the type name.
    terms = words.intersection(code_tokens(cls.body)).difference(code_tokens(error))
    match = _site(fn, error, declaration[1], terms, unit.end_line - unit.start_line + 1)
    if not match or not _reaches(ranked, duplicates, entry, public_fn, unit, error, declaration[1]):
        return None
    return FailureSource(owner, api_index, (i, *_inputs(ranked, duplicates, unit.path, fn, match)))

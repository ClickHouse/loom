"""Find the generated method that invokes a hook named in a behavior question."""

from __future__ import annotations

import ast
import re
from itertools import chain

from server.code.app.search.priors import is_generated_file
from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.ranked_python import plain_function, production_source, source_lines
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import bare_name
from server.code.domain.extract.py_member_reads import _binding_nodes
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.units import CodeUnit


def _without_arguments(text: str) -> str:
    """Keep a passive verb next to its subject even when a call has nested arguments."""
    prose = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif not depth:
            prose.append(char)
    return "".join(prose)


def _hook(query: str, leader: CodeUnit) -> tuple[str, str] | None:
    hooks = {m[0] for m in re.finditer(r"\b__\w+__\b", query)}
    if len(hooks) != 1 or "?" not in query or "~~~" in query or "```" in query:
        return None
    name = hooks.pop()
    api = bare_name(leader.symbol)
    owners = {m[1] for m in re.finditer(rf"(?<![\w.])([a-z]\w*)\.{re.escape(api)}\s*\(", query)}
    if len(owners) != 1:
        return None
    owner = owners.pop()
    if not name.startswith(f"__{owner}_"):
        return None
    # The answer helpers import search. A qualified call can itself be named "define".
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search import function_question as question

    prose = question._QUALIFIED_CALL.sub("call(", query)
    requests = (part for part in re.split(r"(?<=[.?!])\s+", query) if part.endswith("?"))
    if (
        not asks_about_behavior(query)
        or not question._implementation_request(query)
        or question._LOOKUP.search(prose)
        or question._LOCATION.search(prose)
        or question._OTHER_SUBJECT.search(prose)
        or question._asks_for_its_callers(query)
        or any(
            asks_for_named_callers(part, api)
            or asks_for_named_callers(_without_arguments(part), api)
            for part in requests
        )
        or asks_for_named_callers(query, name)
        or asks_for_named_callers(query, "hook")
        or re.search(r"\bexamples?\b", query, re.I)
    ):
        return None
    return name, owner


def _separator(fn: ast.FunctionDef, value: ast.expr, indent: str) -> bool:
    """A custom join can transform the lines or comment out the next call."""
    if isinstance(value, ast.Name):
        name = value.id
        if binding_counts(ast.walk(fn))[name] != 1:
            return False
        for stmt in fn.body:
            match stmt:
                case ast.Assign(targets=[ast.Name(id=target)], value=expr) if target == name:
                    value = expr
                    break
                case ast.AnnAssign(target=ast.Name(id=target), value=ast.expr() as expr) if (
                    target == name
                ):
                    value = expr
                    break
    return (
        isinstance(value, ast.Constant)
        and isinstance(value.value, str)
        and bool(re.fullmatch(r"[ \t]*(?:\r?\n)+" + re.escape(indent), value.value))
    )


def _returns_method(fn: ast.FunctionDef, parts: str) -> bool:
    last = fn.body[-1]
    if not isinstance(last, ast.Return):
        return False
    value = last.value
    if isinstance(value, ast.Tuple) and value.elts:
        value = value.elts[0]
    if not isinstance(value, ast.JoinedStr) or not value.values:
        return False
    fields = value.values
    if isinstance(fields[-1], ast.Constant) and not str(fields[-1].value).strip():
        fields = fields[:-1]
    if not fields or not isinstance(field := fields[-1], ast.FormattedValue):
        return False
    # The joined lines must occupy the method body. A representation can quote the call.
    if field.conversion != -1 or field.format_spec is not None:
        return False
    header = "".join(str(v.value) if isinstance(v, ast.Constant) else "_" for v in fields[:-1])
    signature = re.fullmatch(
        r"""def [^\W\d]\w*\(\s*self\b[^()#'"\n]*\):[ \t]*\r?\n([ \t]+)""", header
    )
    if not signature:
        return False
    body = field.value
    if isinstance(body, ast.IfExp):
        if not isinstance(body.test, ast.Name) or body.test.id != parts:
            return False
        body = body.body
    match body:
        case ast.Call(
            func=ast.Attribute(value=separator, attr="join"), args=[ast.Name(id=name)], keywords=[]
        ):
            return name == parts and _separator(fn, separator, signature[1])
    return False


def _starts_list(step: ast.stmt, parts: str) -> bool:
    match step:
        case ast.Assign(targets=[ast.Name(id=name)]) | ast.AnnAssign(target=ast.Name(id=name)):
            if name != parts:
                return False
            value = step.value
            if isinstance(value, ast.IfExp):
                return isinstance(value.body, ast.List) and isinstance(value.orelse, ast.List)
            return isinstance(value, ast.List)
    return False


def _keeps_call(fn: ast.FunctionDef, stmt: ast.Expr, parts: str) -> bool:
    counts = binding_counts(ast.walk(fn))
    if counts[parts] != 1:
        return False
    args = fn.args
    switches = {
        a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs) if counts[a.arg] == 1
    }
    guard = next((s for s in fn.body if isinstance(s, ast.If) and stmt in s.body), None)
    if guard:
        if not isinstance(guard.test, ast.Name) or guard.test.id not in switches:
            return False
        switches.remove(guard.test.id)
    elif stmt not in fn.body:
        return False

    # An independent option can stay off even when the hook is on.
    path: list[ast.stmt] = []
    for step in fn.body[:-1]:
        if isinstance(step, ast.If):
            if step is guard:
                path.extend(step.body)
                continue
            test = step.test
            if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
                test = test.values[0]
            if isinstance(test, ast.Name) and test.id in switches:
                path.extend(step.orelse)
                continue
        path.append(step)

    if not any(_starts_list(step, parts) for step in path[: path.index(stmt)]):
        return False
    # A nested helper can capture and clear the list, but its return does not exit the builder.
    tree = ast.Module(body=path, type_ignores=[])
    uses: set[ast.expr] = {
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == parts and isinstance(n.ctx, ast.Load)
    }
    for node in _binding_nodes(tree):
        if isinstance(node, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom)):
            return False
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"append", "extend"}
        ):
            uses.discard(node.func.value)
    return not uses


def _emits(unit: CodeUnit, duplicates: list[CodeUnit], call: str) -> bool:
    fn = plain_function(unit, duplicates)
    if not fn:
        return False
    matches = []
    for stmt in _binding_nodes(ast.Module(body=fn.body, type_ignores=[])):
        match stmt:
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=parts), attr="append"),
                    args=[ast.Constant(value=literal)],
                    keywords=[],
                )
            ) if literal == call:
                matches.append((stmt, parts))
    if len(matches) != 1:
        return False
    stmt, parts = matches[0]
    start = min(
        u.start_line
        for u in chain([unit], duplicates)
        if u.path == unit.path and u.symbol == unit.symbol
    )
    # Continuation headers take no source line. Python measures columns in UTF-8 bytes.
    lines = source_lines(unit)
    row = start + stmt.lineno - unit.start_line - 1
    return (
        0 <= row < len(lines)
        and stmt.lineno == stmt.end_lineno
        and call.encode() in lines[row].encode()[stmt.col_offset : stmt.end_col_offset]
        and _returns_method(fn, parts)
        and _keeps_call(fn, stmt, parts)
    )


def select_emitted_hook(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[int, int] | None:
    """Identify the generator and the public function that documents its hook."""
    if not ranked or "__" not in query or len(ranked) + len(duplicates) > 2 * _POOL:
        return None
    leader = ranked[0]
    if (
        leader.kind != "function"
        or leader.via != "both"
        or not production_source(leader)
        or not source_lines(leader)
        or not (target := _hook(" ".join(query.split()), leader))
    ):
        return None
    name, owner = target
    package = leader.path.rpartition("/")[0]
    call = f"self.{name}()"
    candidates = [
        (i, u)
        for i, u in enumerate(chain(ranked, duplicates))
        if u.kind == "function"
        and u.path.rpartition("/")[0] == package
        and call in u.body
        and production_source(u)
    ]
    if len(candidates) != 1:
        return None
    i, unit = candidates[0]
    if (
        not 0 < i < len(ranked)
        or unit.via != "both"
        or not 0 < unit.vector_rank <= _POOL_KEEP
        or not 0 < unit.lexical_rank <= _POOL_KEEP
        or re.search(r"(?:^|/)(?:examples?|tests?)\.py$", unit.path, re.I)
        or is_generated_file(unit.path)
        or not _emits(unit, duplicates, call)
    ):
        return None
    mention = re.compile(rf"\b{re.escape(name)}\b")
    for j, entry in enumerate(ranked[:_FIRST_PAGE]):
        if (
            entry.path == unit.path
            and entry.via == "both"
            and bare_name(entry.symbol) in {owner, bare_name(leader.symbol)}
            and production_source(entry)
            and mention.search("".join(source_lines(entry)))
            and (fn := plain_function(entry, duplicates))
            and mention.search(ast.get_docstring(fn, clean=False) or "")
        ):
            return i, j
    return None

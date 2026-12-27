"""Find returned mapping entries that a Python option copies unchanged."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from hashlib import sha256
from typing import NamedTuple

from loom.file_intent import location_request

_SETTING = re.compile(
    r"(?i:(?:(?:when|if) I (?:load|import|parse|convert|deserialize) )?with|"
    r"when|if|for|I (?:use|set)) +"
    r"([a-z][a-z_]*) *= *([A-Z][A-Z_]+)"
)
_ENTRY = r"(?:keys?|values?|items?|entries|entry)"
_INPUT = (
    r"(?:(?:an?|the|my) )?(?:(?:unknown|unrecognized|unexpected|extra|additional|original) )?"
    rf"(?:input )?{_ENTRY}(?: in (?:my|the) input)?"
)
_OUTPUT = (
    r"(?:(?:an?|the|my) )?(?:(?:result|output)(?: (?:map|mapping|dictionary))?|"
    r"(?:returned|resulting|loaded) (?:object|data|map|mapping|dictionary))"
)
_OBSERVATION = re.compile(
    rf"{_INPUT} (?:appears?|arrives?|remains?|shows? up|turns? up|comes? through|is|are) unchanged"
    r"(?: in (?:my|the|an?) (?:loaded |returned )?(?:mapping|data|object|result|output))?"
)
_PASSIVE = re.compile(
    rf"where (?:is|are|does|do) ({_INPUT}|it|they) (?:get )?(?:copied|passed through)"
)
_ACTIVE = re.compile(
    r"(?:where does (?:the code|it) copy|"
    r"(?:which|what) (?:function|method|line|code) copies) "
    rf"({_INPUT}|it|them)"
)
_DESTINATION = re.compile(rf" (?:unchanged |verbatim )?(?:in|to|into) {_OUTPUT}$")


_EXTRA = re.compile(r"\b(?:unknown|unrecognized|unexpected|extra|additional)\b")


def _unrecognized(key: bytes) -> bytes:
    return sha256(b"unrecognized:" + key).digest()


def _setting(name: str, value: str) -> bytes:
    return sha256((name + "=" + value).encode()).digest()


def _condition(report: str, action: str) -> tuple[re.Match[str], str, str] | None:
    if assignment := _SETTING.match(report):
        tail = report[assignment.end() :]
        if not tail:
            return assignment, "", action
        if tail.startswith(", ") and _OBSERVATION.fullmatch(tail[2:]):
            return assignment, tail[2:], action
    elif not report and (assignment := _SETTING.search(action)):
        if assignment.end() == len(action) and action[: assignment.start()].endswith(" "):
            return assignment, "", action[: assignment.start()].rstrip(" ,")
    return None


def copy_setting(query: str) -> bytes | None:
    """Match one option, the entry to preserve and the direction of the copy."""
    if len(query) > 256 or query.count("=") != 1 or not (request := location_request(query)):
        return None
    if not (parts := _condition(*request)):
        return None
    assignment, observation, action = parts
    words = action.lower()
    if not (dest := _DESTINATION.search(words)):
        return None
    src = words[: dest.start()]
    move = _PASSIVE.fullmatch(src) or _ACTIVE.fullmatch(src)
    if not move or (not observation and move[1] in ("it", "they", "them")):
        return None
    key = _setting(assignment[1], assignment[2])
    return _unrecognized(key) if _EXTRA.search(move[1]) or _EXTRA.search(observation) else key


def _name(expr: ast.AST) -> str:
    return expr.id if isinstance(expr, ast.Name) else ""


def _assignment(stmt: ast.stmt) -> tuple[ast.expr, ast.expr] | None:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return stmt.targets[0], stmt.value
    return None


class _Copy(NamedTuple):
    name: str
    option: str
    source: str
    key: str


def _field_set(parent: list[ast.stmt], removed: ast.expr, copy: _Copy, args: set[str]) -> bool:
    # A second subtraction can turn an exclusion into an allowlist. Require
    # a literal set or a field projection independent of the input.
    if len(parent) < 2 or not (prior := _assignment(parent[-2])):
        return False
    if not _name(removed) or _name(prior[0]) != _name(removed):
        return False
    value = prior[1]
    if isinstance(value, ast.Set):
        return all(isinstance(node, ast.Constant) for node in value.elts)
    if not isinstance(value, ast.SetComp) or len(value.generators) != 1:
        return False
    gen = value.generators[0]
    if gen.ifs or gen.is_async:
        return False
    source = gen.iter
    if isinstance(source, ast.Call):
        if (
            source.args
            or source.keywords
            or not isinstance(source.func, ast.Attribute)
            or source.func.attr != "items"
        ):
            return False
        source = source.func.value
    if not isinstance(source, ast.Attribute) or _name(source.value) not in args - {
        copy.source,
        copy.name,
    }:
        return False
    bound = {n.id for n in ast.walk(gen.target) if isinstance(n, ast.Name)}
    return bool(bound) and all(
        not isinstance(n, ast.Call) and (not isinstance(n, ast.Name) or n.id in bound)
        for n in ast.walk(value.elt)
    )


def _iterates_keys(parent: list[ast.stmt], copy: _Copy, builtin: bool, args: set[str]) -> bool:
    loop = parent[-1]
    if not isinstance(loop, ast.For):
        return False
    # Plain writes still compete. Only a loop over the input can prove
    # a write for unrecognized keys, with no intervening filter or jump.
    source, key = copy.source, copy.key
    if _name(loop.target) != key or len(loop.body) > 2:
        return False
    if len(loop.body) == 2:
        prior = _assignment(loop.body[0])
        if not prior or _name(prior[0]) in ("", key):
            return False
    expr = loop.iter
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Sub):
        if not _field_set(parent, expr.right, copy, args):
            return False
        expr = expr.left
    if not isinstance(expr, ast.Call):
        return _name(expr) == source
    if expr.keywords:
        return False
    if isinstance(expr.func, ast.Attribute):
        return expr.func.attr == "keys" and not expr.args and _name(expr.func.value) == source
    return (
        builtin
        and _name(expr.func) == "set"
        and len(expr.args) == 1
        and _name(expr.args[0]) == source
    )


def _source(block: list[ast.stmt], value: ast.expr, result: str, key: str) -> str:
    # Follow at most the preceding local binding in the same straight-line block.
    if isinstance(value, ast.Name) and len(block) > 1:
        prior = _assignment(block[-2])
        if value.id in (key, result):
            return ""
        if prior and _name(prior[0]) == value.id:
            value = prior[1]
    if not isinstance(value, ast.Subscript) or not key or _name(value.slice) != key:
        return ""
    return _name(value.value)


def _guard(branch: ast.If, block: list[ast.stmt], result: str, args: set[str]) -> _Copy | None:
    test = branch.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(branch.body) == 1
    ):
        return None
    name, option = _name(test.left), _name(test.comparators[0])
    if name.isupper():
        name, option = option, name
    write = _assignment(branch.body[0])
    if name not in args or option in args or not option.isupper() or not write:
        return None
    dest, value = write
    if not isinstance(dest, ast.Subscript) or _name(dest.value) != result:
        return None
    key = _name(dest.slice)
    source = _source(block, value, result, key)
    if source not in args or source in (name, result):
        return None
    return _Copy(name, option, source, key)


def _local_output(stmt: ast.stmt, result: str) -> bool:
    target: ast.expr
    if isinstance(stmt, ast.AnnAssign) and stmt.value:
        target, value = stmt.target, stmt.value
    elif assigned := _assignment(stmt):
        target, value = assigned
    else:
        return False
    return _name(target) == result and (
        isinstance(value, ast.Dict)
        and not value.keys
        or isinstance(value, ast.Call)
        and not value.args
        and not value.keywords
    )


def _tail(fn: ast.FunctionDef | ast.AsyncFunctionDef, builtin: bool) -> list[tuple[bytes, bool]]:
    if len(fn.body) < 2 or not isinstance(ret := fn.body[-1], ast.Return) or not ret.value:
        return []
    result = _name(ret.value)
    if not result or not isinstance(fn.body[-2], (ast.If, ast.For)):
        return []
    args = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    # A local assignment can detach the condition or the input from its argument.
    nodes = list(ast.walk(fn))
    if any(
        isinstance(
            n,
            (
                ast.Global,
                ast.Nonlocal,
                ast.Import,
                ast.ImportFrom,
                ast.Match,
                ast.ExceptHandler,
                ast.NamedExpr,
            ),
        )
        or (isinstance(n, ast.If) and isinstance(n.test, ast.Constant))
        for n in nodes
    ):
        return []
    uses = Counter(n.id for n in nodes if isinstance(n, ast.Name))
    writes = Counter(
        n.id for n in nodes if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)
    )
    # A nested definition binds its name without a Name(Store) node.
    writes.update(
        n.name
        for n in nodes
        if n is not fn and isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    )
    if (
        writes[result] != 1
        or result in args
        or not any(_local_output(stmt, result) for stmt in fn.body[:-2])
    ):
        return []
    args -= writes.keys()
    if len(args) < 2:
        return []
    params = {n.arg for n in nodes if isinstance(n, ast.arg)}
    keys = []
    pending: list[tuple[list[ast.stmt], list[ast.stmt] | None]] = [(fn.body[:-1], None)]
    while pending:
        block, parent = pending.pop()
        if any(
            isinstance(stmt, (ast.Return, ast.Raise, ast.Continue, ast.Break))
            for stmt in block[:-1]
        ):
            continue
        last = block[-1]
        if isinstance(last, ast.If):
            copy = _guard(last, block, result, args)
            if (
                copy
                and copy.option not in params
                and not writes[copy.option]
                and uses[copy.option] == 1
            ):
                extra = parent is not None and _iterates_keys(parent, copy, builtin, args)
                keys.append((_setting(copy.name, copy.option), extra))
            pending.append((last.body, None))
            if last.orelse:
                pending.append((last.orelse, None))
        elif isinstance(last, ast.For) and not last.orelse:
            pending.append((last.body, block))
    return keys


def _builtin_set(tree: ast.Module) -> bool:
    # A locally defined set() can discard arbitrary keys.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "set" and not isinstance(node.ctx, ast.Load):
            return False
        if isinstance(node, ast.arg) and node.arg == "set":
            return False
        if (
            isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "set"
        ):
            return False
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) in ("set", "*"):
            return False
    return True


def _file_copies(
    source: str, names: set[str], tree: ast.Module | None
) -> list[tuple[bytes, bool]] | None:
    """A parse failure could hide a competing copy. Drop this shortcut for the listing."""
    # Keep the filter necessary even for a multiline or parenthesized rival.
    if "==" not in source or source.count("[") < 2 or "return" not in source:
        return []
    try:
        if tree is None:
            tree = ast.parse(source)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    # Only module functions and direct methods qualify on their own. Other
    # indexed definitions can still compete with an otherwise unique site.
    builtin = _builtin_set(tree)
    direct = set(tree.body)
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef):
            direct.update(cls.body)
    keys = []
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            found = _tail(node, builtin)
            if node not in direct and found:
                return None
            keys.extend(found)
        # Functions cannot be declared inside Python expressions.
        pending.extend(n for n in ast.iter_child_nodes(node) if not isinstance(n, ast.expr))
    return keys


# Gate the whole pass, never a competing file. If one direct write looks plausible,
# check every possible rival including parenthesized and multiline comparisons.
_WRITE = re.compile(
    r"(?:if|elif)[ \t]+(?:\([ \t]*)?"
    r"(?:[a-z][a-z_]*[ \t]*==[ \t]*[A-Z][A-Z_]+|[A-Z][A-Z_]+[ \t]*==[ \t]*[a-z][a-z_]*)"
    r"[ \t]*(?:\)[ \t]*)?:[ \t]*(?:\r?\n[ \t]*)?\w+[ \t]*\["
)


def returned_copies(
    sources: Mapping[str, str], names: Mapping[str, set[str]], trees: Mapping[str, ast.Module]
) -> dict[bytes, str]:
    matches: dict[bytes, str] = {}
    if not any(_WRITE.search(source) for source in sources.values()):
        return matches
    for path, source in sources.items():
        keys = _file_copies(source, names[path], trees.get(path))
        if keys is None:
            return {}
        for key, extra in keys:
            # One unknown candidate vetoes either shortcut, regardless of order.
            if key in matches:
                matches[key] = ""
                matches.pop(_unrecognized(key), None)
            else:
                matches[key] = path
                if extra:
                    matches[_unrecognized(key)] = path
    return matches

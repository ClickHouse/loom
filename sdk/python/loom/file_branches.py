"""Find returned mapping entries that a Python option copies unchanged."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from hashlib import sha256

from loom.file_intent import location_request

_SETTING = re.compile(
    r"(?i:(?:(?:when|if) I (?:load|import|parse|convert|deserialize) )?with|"
    r"when|if|for|I (?:use|set)) "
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
    return _setting(assignment[1], assignment[2])


def _name(expr: ast.AST) -> str:
    return expr.id if isinstance(expr, ast.Name) else ""


def _assignment(stmt: ast.stmt) -> tuple[ast.expr, ast.expr] | None:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return stmt.targets[0], stmt.value
    return None


def _iterates_keys(loop: ast.For, source: str, key: str) -> bool:
    # Intersection, an allowlist, or iterating another argument cannot
    # establish that an unrecognized input entry reaches this write.
    if not key or _name(loop.target) != key:
        return False
    expr = loop.iter
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Sub):
        if not _name(expr.right) or _name(expr.right) == source:
            return False
        expr = expr.left
    if not isinstance(expr, ast.Call):
        return _name(expr) == source
    if expr.keywords:
        return False
    if isinstance(expr.func, ast.Attribute):
        return expr.func.attr == "keys" and not expr.args and _name(expr.func.value) == source
    return _name(expr.func) == "set" and len(expr.args) == 1 and _name(expr.args[0]) == source


def _copies(loop: ast.For, value: ast.expr, result: str, key: str, args: set[str]) -> bool:
    block = loop.body
    # Follow at most the preceding local binding in the same straight-line block.
    # No intervening filters or jumps may skip a subset of the input.
    if len(block) == 2:
        prior = _assignment(block[0])
        if not prior or not (local := _name(prior[0])) or local in (key, result):
            return False
        if _name(value) == local:
            value = prior[1]
    elif len(block) != 1:
        return False
    return (
        isinstance(value, ast.Subscript)
        and _name(value.value) in args
        and _name(value.value) != result
        and _iterates_keys(loop, _name(value.value), key)
        and _name(value.slice) == key
    )


def _guard(loop: ast.For, result: str, args: set[str]) -> tuple[str, str] | None:
    branch = loop.body[-1]
    if not isinstance(branch, ast.If):
        return None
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
    return (
        (name, option) if _copies(loop, value, result, _name(dest.slice), args - {name}) else None
    )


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


def _tail(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[bytes]:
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
    pending = [fn.body[:-1]]
    while pending:
        block = pending.pop()
        if any(
            isinstance(stmt, (ast.Return, ast.Raise, ast.Continue, ast.Break))
            for stmt in block[:-1]
        ):
            continue
        last = block[-1]
        if isinstance(last, ast.If):
            pending.append(last.body)
            if last.orelse:
                pending.append(last.orelse)
        elif isinstance(last, ast.For) and not last.orelse:
            pair = _guard(last, result, args)
            if pair and pair[1] not in params and not writes[pair[1]] and uses[pair[1]] == 1:
                keys.append(_setting(*pair))
    return keys


def _file_copies(source: str, names: set[str], tree: ast.Module | None) -> list[bytes] | None:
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
    direct = set(tree.body)
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef):
            direct.update(cls.body)
    keys = []
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            found = _tail(node)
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
        for key in keys:
            matches[key] = path if key not in matches else ""
    return matches

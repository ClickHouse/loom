"""Reading a Python SDK module's classes for the tests that scan how it reads: a class's
methods with those of its related classes, the functions that post their first parameter
as an automatic read, and the reads a function makes (`reads`)."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Set

Function = ast.FunctionDef | ast.AsyncFunctionDef
# A read a function makes: its kind, the ops it names (None when its source names none) and
# its line.
Read = tuple[str, set[str] | None, int]

# A call that posts the op it names as it is.
PLAIN_CALLS = frozenset(
    {"call", "_call", "_capture_call", "call_with_meta", "post", "post_with_meta"}
)


def classes_of(tree: ast.Module) -> dict[str, ast.ClassDef]:
    """The module's top-level classes by name."""
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def methods_of(
    tree: ast.Module, name: str, *, subclasses: bool = True
) -> dict[str, list[Function]]:
    """The methods of class `name` and of its bases in the module, by name, and with
    `subclasses` those of every class there that derives from one of them: a base's method
    may call one a subclass defines."""
    classes = classes_of(tree)
    bases = {
        cls.name: {b.id for b in cls.bases if isinstance(b, ast.Name)} & classes.keys()
        for cls in classes.values()
    }
    related = {name}
    while True:
        grown = related | {base for cls in related for base in bases[cls]}
        if subclasses:
            grown |= {cls for cls, of in bases.items() if of & grown}
        if grown == related:
            break
        related = grown
    found: dict[str, list[Function]] = {}
    for cls_name in sorted(related):
        for node in classes[cls_name].body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.setdefault(node.name, []).append(node)
    return found


def read_wrappers(tree: ast.Module) -> set[str]:
    """The module's functions and methods that post their first parameter as an automatic
    read (`haystack.LoomDocumentStore._read`)."""
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in (*node.args.posonlyargs, *node.args.args) if a.arg != "self"]
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "automatic_read"
                and call.args
                and isinstance(call.args[0], ast.Name)
                and params
                and call.args[0].id == params[0]
            ):
                found.add(node.name)
    return found


def class_ops(tree: ast.Module) -> set[str]:
    """Every class-level `op = "<op>"` of the module."""
    return {
        node.value.value
        for cls in classes_of(tree).values()
        for node in cls.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "op" for t in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def _op_of(node: ast.expr | None, ops: Set[str]) -> set[str] | None:
    """The ops `node` names: a string's, or every one of `ops` for `self.op`; None when it
    names none."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    is_self_op = (
        isinstance(node, ast.Attribute)
        and node.attr == "op"
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )
    return set(ops) if is_self_op else None


def reads(
    fns: list[Function],
    *,
    typed: Set[tuple[str, str]],
    content: Set[str],
    wrappers: Set[str],
    ops: Set[str] = frozenset(),
) -> Iterator[Read]:
    """Each read the functions make, by kind. `automatic`: through `automatic_read`, one of
    `wrappers`, or `automatic_read` handed on with its op after it
    (`self._run(self.agent.automatic_read, "memory.search", ...)`). `typed`: a typed client
    read named in `typed` (`<agent>.memory.search`, called or handed on) or `recall`.
    `plain`: one of `PLAIN_CALLS` posting an op of `content`. `ops` are the class-level ops
    `self.op` stands for."""
    for fn in fns:
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and (node.value.attr, node.attr) in typed
            ):
                yield "typed", None, node.lineno
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
            first = node.args[0] if node.args else None
            handed = [
                i
                for i, arg in enumerate(node.args)
                if isinstance(arg, ast.Attribute) and arg.attr == "automatic_read"
            ]
            if attr == "automatic_read" or attr in wrappers:
                yield "automatic", _op_of(first, ops), node.lineno
            elif handed and len(node.args) > handed[0] + 1:
                yield "automatic", _op_of(node.args[handed[0] + 1], ops), node.lineno
            elif attr == "recall":
                yield "typed", None, node.lineno
            elif attr in PLAIN_CALLS and (named := _op_of(first, ops)) and named & content:
                yield "plain", named, node.lineno

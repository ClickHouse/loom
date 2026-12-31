"""Reading a Python SDK module for the tests that scan how it reads: a class's methods with
those of its related classes, every function by name, the functions that post their first
parameter through a sender, the typed client methods that post a read, and the reads a
function makes (`reads`)."""

from __future__ import annotations

import ast
import functools
from collections.abc import Callable, Iterator, Set
from pathlib import Path

from scripts.codegen.op_reach_census import sdk_index
from scripts.codegen.sdk_py_client_gen import split_op

ROOT = Path(__file__).resolve().parents[2]

Function = ast.FunctionDef | ast.AsyncFunctionDef
# A read a function makes: its kind, the ops it names (None when its source names none) and
# its line.
Read = tuple[str, set[str] | None, int]

# The senders that post the op they are given as it is, and the one that marks it.
PLAIN_CALLS = frozenset(
    {"call", "_call", "_capture_call", "call_with_meta", "post", "post_with_meta"}
)
AUTOMATIC_READ = frozenset({"automatic_read"})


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


def functions(tree: ast.Module) -> Iterator[tuple[str, Function]]:
    """Each function of the module by name, a method as `Class.method`; a function defined
    inside one is part of it."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{item.name}", item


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


def senders(tree: ast.Module, through: frozenset[str]) -> frozenset[str]:
    """`through` and the module's functions and methods that post their first parameter
    through one of them (`haystack.LoomDocumentStore._read` through `automatic_read`)."""
    found = set(through)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in (*node.args.posonlyargs, *node.args.args) if a.arg != "self"]
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in through
                and call.args
                and isinstance(call.args[0], ast.Name)
                and params
                and call.args[0].id == params[0]
            ):
                found.add(node.name)
    return frozenset(found)


@functools.cache
def typed_reads(content: frozenset[str]) -> dict[tuple[str, str], frozenset[str]]:
    """(attribute, method) → the ops of `content` a typed client method posts: the generated
    method of each op (`agent.client.memory.user_corrections_list`) and each method of a
    hand-written client that posts one (`agent.knowledge.search_page`)."""
    typed: dict[tuple[str, str], set[str]] = {}
    for op in content:
        typed.setdefault(split_op(op), set()).add(op)
    classes, attrs = sdk_index(ROOT)
    for attr, cls in attrs.items():
        for method, ops in classes.get(cls, {}).items():
            if ops & content:
                typed.setdefault((attr, method), set()).update(ops & content)
    return {name: frozenset(ops) for name, ops in typed.items()}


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
    content: frozenset[str],
    automatic: Set[str],
    plain: Set[str],
    ops: Set[str] = frozenset(),
) -> Iterator[Read]:
    """Each read of an op of `content` the functions make, by kind. `automatic`: through one
    of `automatic`, called or handed on with its op after it
    (`self._run(self.agent.automatic_read, "memory.search", ...)`). `typed`: through a typed
    client method (`typed_reads`), called or handed on. `plain`: through one of `plain`,
    called or handed on. `ops` are the class-level ops `self.op` stands for."""
    typed = typed_reads(content)
    for fn in fns:
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
                posted = typed.get((node.value.attr, node.attr))
                if posted:
                    yield "typed", set(posted), node.lineno
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
            first = node.args[0] if node.args else None
            handed = [
                (i, arg.attr)
                for i, arg in enumerate(node.args)
                if isinstance(arg, ast.Attribute) and arg.attr in automatic | plain
            ]
            if attr in automatic:
                yield "automatic", _op_of(first, ops), node.lineno
            elif handed and len(node.args) > handed[0][0] + 1:
                (at, sender), *_ = handed
                named = _op_of(node.args[at + 1], ops)
                if sender in automatic:
                    yield "automatic", named, node.lineno
                elif named and named & content:
                    yield "plain", named, node.lineno
            elif attr in plain and (named := _op_of(first, ops)) and named & content:
                yield "plain", named, node.lineno


def reader(tree: ast.Module, content: frozenset[str]) -> Callable[[list[Function]], Iterator[Read]]:
    """`reads` of `content` for functions of `tree`, through its senders and class ops."""
    return functools.partial(
        reads,
        content=content,
        automatic=senders(tree, AUTOMATIC_READ),
        plain=senders(tree, PLAIN_CALLS),
        ops=class_ops(tree),
    )

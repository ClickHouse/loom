"""Reading a Python SDK module's classes for the tests that scan how it reads: a class's
methods with those of its related classes, and the functions that post their first
parameter as an automatic read."""

from __future__ import annotations

import ast

Function = ast.FunctionDef | ast.AsyncFunctionDef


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
        params = [a.arg for a in node.args.args if a.arg != "self"]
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

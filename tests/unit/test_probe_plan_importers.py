"""A read plan with a fixed reader is the leak probe's alone. `source_access.probe_plan`
builds a plan that reads as a synthetic identity in place of the directory's answer, so a
request that reached it could read as someone else. These checks read `server/` and fail
when anything but the leak probe imports it, or when `_fixed_reader` is set anywhere but
where `probe_plan` sets it and `_refresh_scope` carries it."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
ACCESS = "server/knowledge/app/source_access.py"
PROBE = "server/knowledge/app/leak_probe.py"


def _trees() -> Iterator[tuple[str, ast.Module]]:
    root = SERVER.parent
    for path in sorted(SERVER.rglob("*.py")):
        yield path.relative_to(root).as_posix(), ast.parse(path.read_text(), filename=str(path))


def _enclosing(tree: ast.Module) -> dict[ast.AST, str]:
    """Each node of `tree` -> the name of the function it is in, '' at module level."""
    owner: dict[ast.AST, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (
                child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else name
            )
            owner[child] = inner
            walk(child, inner)

    walk(tree, "")
    return owner


def test_only_the_leak_probe_reaches_probe_plan() -> None:
    """Fails when a module other than the leak probe names `probe_plan`, by import or as
    an attribute of `source_access`."""
    users = set()
    for path, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(a.name == "probe_plan" for a in node.names):
                users.add(path)
            elif isinstance(node, ast.Attribute) and node.attr == "probe_plan":
                users.add(path)
    assert users == {PROBE}


def test_a_fixed_reader_is_set_only_where_the_probe_plan_is_built_and_carried() -> None:
    sites = set()
    for path, tree in _trees():
        owner = _enclosing(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Attribute) and target.attr == "_fixed_reader":
                        sites.add((path, owner[node]))
            elif isinstance(node, ast.Call) and any(
                k.arg == "_fixed_reader" for k in node.keywords
            ):
                sites.add((path, owner[node]))
    assert sites == {(ACCESS, "probe_plan"), (ACCESS, "_refresh_scope")}

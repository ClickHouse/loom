"""Reading a module's top-level assignments from its source with `ast`, for the tests
that hold code the unit job does not install, such as the source worker's, to the
server's."""

from __future__ import annotations

import ast
from pathlib import Path


def assigned(path: Path, name: str) -> ast.expr:
    """The value expression assigned to `name` at the top of the module at `path`."""
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node.value
    raise AssertionError(f"{path} assigns no {name}")

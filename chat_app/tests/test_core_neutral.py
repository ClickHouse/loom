"""The core knows no platform: no module outside an adapter's own package imports it,
and the core suite runs unchanged on two unlike platforms (`core/conftest.py`)."""

from __future__ import annotations

import ast
import pkgutil
from pathlib import Path

from loom_chat_app import adapters

PACKAGE = Path(__file__).resolve().parents[1] / "loom_chat_app"


def _imported(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_no_module_outside_an_adapter_imports_that_adapter() -> None:
    packaged = {m.name for m in pkgutil.iter_modules(adapters.__path__) if m.ispkg}
    assert {"testing", "slack"} <= packaged
    crossing: list[str] = []
    for path in PACKAGE.rglob("*.py"):
        where = path.relative_to(PACKAGE).parts
        own = where[1] if where[0] == "adapters" and len(where) > 2 else ""
        for name in _imported(ast.parse(path.read_text(encoding="utf-8"))):
            parts = name.split(".")
            if parts[:2] == ["loom_chat_app", "adapters"] and len(parts) > 2:
                if parts[2] in packaged and parts[2] != own:
                    crossing.append(f"{'/'.join(where)} imports {name}")
    assert crossing == []

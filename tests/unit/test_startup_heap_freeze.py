"""Startup ends with `gc.collect()` then `gc.freeze()`, before the workers start, so a full
collection walks only what requests and passes allocate. The workers child's freeze is in
`test_workers_child.py`."""

from __future__ import annotations

import ast
import gc
import weakref
from pathlib import Path

from server import boot


def test_the_freeze_collects_first_so_no_garbage_is_kept() -> None:
    # A full collection moves the interpreter's immortal objects to the permanent
    # generation: the count a freeze adds to.
    gc.collect()
    baseline = gc.get_freeze_count()

    class Node:
        pass

    node = Node()
    node.self = node  # type: ignore[attr-defined]  # a cycle only the collector frees
    gone = weakref.ref(node)
    gc.disable()
    try:
        del node
        boot.freeze_startup_heap()
    finally:
        gc.enable()
    assert gone() is None
    assert gc.get_freeze_count() > baseline


def test_the_lifespan_freezes_after_its_startup_gates_and_before_its_workers_start() -> None:
    """The calls the lifespan makes, in the order it makes them (its syntax tree)."""
    tree = ast.parse((Path(boot.__file__).parent / "main.py").read_text())
    lifespan = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )
    calls = [
        ast.unparse(n.func)
        for n in sorted(
            ast.walk(lifespan), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))
        )
        if isinstance(n, ast.Call)
    ]
    wanted = ["_readiness.run_startup_gates", "boot.freeze_startup_heap", "supervisor.start_all"]
    assert [c for c in calls if c in wanted] == wanted

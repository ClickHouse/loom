"""The route table of the memory protection: what the rule does in every op that is not
read-only, and in every module that leaves a protected memory or is exempt from the rule.

A defect these fail on: a new op, or a new worker, that changes memories and that nobody
judged against the rule."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import get_args

from server.memory.domain import protection as p
from server.memory.domain.review_policy import NO_SHARED_CONTENT
from server.operations.registry import ALL_OPERATIONS

SERVER = Path(__file__).resolve().parents[2] / "server"
# The definitions of the calls below.
OWN = {"server.memory.domain.protection", "server.memory.store.protection_gate"}


def _calls(name: str) -> dict[str, list[ast.Call]]:
    """Each server module that calls a function `name`, with the calls."""
    found: dict[str, list[ast.Call]] = {}
    for path in SERVER.rglob("*.py"):
        if f"{name}(" not in (text := path.read_text()):
            continue
        module = ".".join(path.relative_to(SERVER.parent).with_suffix("").parts)
        calls = [
            node
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", "")) == name
        ]
        if calls and module not in OWN:
            found[module] = calls
    return found


def _modules(outcome: str) -> Counter[str]:
    return Counter(m for r in p.ROUTES if r.outcome == outcome for m in r.modules)


def test_every_writing_op_has_a_class() -> None:
    """Fails for an op that is not read-only and that neither table names: a new writing
    op is judged against the rule before it merges."""
    writing = {op.name for op in ALL_OPERATIONS if not op.read_only}
    routed = Counter(op for route in p.ROUTES for op in route.ops)
    assert [op for op, n in routed.items() if n > 1] == [], "an op is in two routes"
    missing = sorted(writing - routed.keys() - NO_SHARED_CONTENT.keys())
    assert missing == [], (
        f"{missing}: name each in protection.ROUTES with what the rule does there, or in "
        "review_policy.NO_SHARED_CONTENT with why it changes no memory"
    )
    assert routed.keys() - writing == set()
    assert routed.keys() & NO_SHARED_CONTENT.keys() == set()


def test_every_module_that_skips_is_listed() -> None:
    assert _modules(p.SKIPS_AND_COUNTS) == Counter(_calls("skipper").keys())


def test_exempt_causes_are_named_once() -> None:
    """Fails for a cause no route explains, and for a module that opens an exemption its
    route does not name: whatever it writes there is judged by no rule."""
    causes = {r.cause: r.modules for r in p.ROUTES if r.outcome == p.EXEMPT}
    assert sorted(str(r.cause) for r in p.ROUTES if r.outcome == p.EXEMPT) == sorted(
        get_args(p.Cause)
    )
    opened = {
        (str(call.args[0].value), module)
        for module, calls in _calls("exempt").items()
        for call in calls
        if call.args and isinstance(call.args[0], ast.Constant)
    }
    assert opened == {(cause, m) for cause, modules in causes.items() for m in modules}
    assert all(r.cause is None for r in p.ROUTES if r.outcome != p.EXEMPT)

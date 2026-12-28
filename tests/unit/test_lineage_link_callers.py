"""Only decision lineage writes the decision relations: no module of `server/` outside
LINEAGE_LINK_CALLERS calls `assert_lineage_links`, and only the link writer passes
`lineage` to the registry's `normalise` or to its own `normalised` or `plan`, a `**` splat
counted as passing it. A defect this fails on: a source, finding or push path that states a decision
relation through the lineage door."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
WRITER = "server/knowledge/app/item_links_write.py"
# the modules that call the lineage writer, each holding its decision's lease
LINEAGE_LINK_CALLERS: frozenset[str] = frozenset({"server/memory/app/decision_lineage_links.py"})
# the calls that take `lineage`, a keyword-only argument of each
GUARDED: frozenset[str] = frozenset({"normalise", "normalised", "plan", "_checked"})


def _called(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _may_pass_lineage(text: str) -> bool:
    """Whether a module's text can pass `lineage`: it names it, or it splats a mapping
    built elsewhere into a call that may be a guarded one."""
    return "lineage" in text or ("**" in text and any(f"{name}(" in text for name in GUARDED))


@functools.cache
def _calls() -> tuple[tuple[str, ast.Call], ...]:
    """Every call in a module that can pass `lineage` (`_may_pass_lineage`)."""
    out: list[tuple[str, ast.Call]] = []
    for path in sorted(SERVER.rglob("*.py")):
        text = path.read_text()
        if not _may_pass_lineage(text):
            continue
        tree = ast.parse(text, filename=str(path))
        rel = path.relative_to(ROOT).as_posix()
        out.extend((rel, n) for n in ast.walk(tree) if isinstance(n, ast.Call))
    return tuple(out)


def _passes_lineage(call: ast.Call) -> bool:
    """A `lineage` keyword that is not a literal False, or a `**` splat, which may hold one."""
    return any(
        k.arg is None
        or (
            k.arg == "lineage"
            and not (isinstance(k.value, ast.Constant) and k.value.value is False)
        )
        for k in call.keywords
    )


def test_only_the_listed_modules_call_the_lineage_writer() -> None:
    callers = {rel for rel, call in _calls() if _called(call) == "assert_lineage_links"}
    assert callers == LINEAGE_LINK_CALLERS


def test_only_the_link_writer_passes_lineage_to_the_registry_or_the_plan() -> None:
    passing = {rel for rel, call in _calls() if _called(call) in GUARDED and _passes_lineage(call)}
    assert passing == {WRITER}


def test_the_scan_sees_a_call_by_name_and_by_attribute() -> None:
    text = (
        "relations.normalise(ix, s, a, b, f, t, lineage=True)\n"
        "assert_lineage_links(owner, [], writer=w)\n"
        "plan(org, ns, [], lineage=False)\n"
        "_checked(ix, link, **opts)\n"
    )
    calls = [n for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Call)]
    assert [(_called(c), _passes_lineage(c)) for c in calls] == [
        ("normalise", True),
        ("assert_lineage_links", False),
        ("plan", False),
        ("_checked", True),
    ]
    # a module that never names `lineage` is scanned once it splats into a guarded call
    assert _may_pass_lineage("plan(org, ns, [], **opts)\n")
    assert not _may_pass_lineage("plan(org, ns, [])\n") and not _may_pass_lineage("f(**opts)")

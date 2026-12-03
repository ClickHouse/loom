"""Every broad `except` in the code and memory apps either names its fallback in
`degraded` or is listed, with why it need not, in `degraded_unnoted.txt`; and every
fallback that feeds provider health names a provider whose success clears it."""

from __future__ import annotations

import ast
from pathlib import Path

from server.core.paths import REPO_ROOT

_DIRS = ("server/code/app", "server/memory/app")
# The index plane's own passes, like the workers and stores outside these dirs.
_EXCLUDED = ("server/code/app/index/",)
_ALLOWLIST = Path(__file__).with_name("degraded_unnoted.txt")
_CATEGORIES = {
    # a cache, memo or precomputed read that falls back to the live read
    "cache_fallback",
    # another source or path answers in full
    "full_answer_fallback",
    # a write or a side effect; the answer read is whole
    "write",
    # spans, metrics, logs, ledgers
    "telemetry",
    # a settings lookup that falls back to its default
    "settings",
    # a cut by a budget the caller or the op sets
    "budget",
    # a cut by the call's own deadline
    "own_deadline",
    # no response path: a background pass, startup or cleanup in an app module
    "logged_only_nonanswer",
    # the caller names the fallback from what the handler returns (the line says where)
    "noted_by_caller",
}
_NOTES = {"partial", "note", "restore"}


def _broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    names = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return any(isinstance(n, ast.Name) and n.id in {"Exception", "BaseException"} for n in names)


def _is_degradations(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id.lstrip("_") == "degradations"


def _notes(h: ast.ExceptHandler) -> bool:
    """The handler always raises (a `raise` among its own statements, not under an `if`),
    names its fallback (`degradations.partial` / `note` / `restore`), or keeps the failure's
    text for the answer (`caller_text(e)`: a kept failure noted on each answer served from
    it, or a failure field of the response)."""
    if any(isinstance(s, ast.Raise) for s in h.body):
        return True
    for n in ast.walk(ast.Module(body=h.body, type_ignores=[])):
        if not isinstance(n, ast.Call):
            continue
        if isinstance(n.func, ast.Attribute):
            if n.func.attr in _NOTES and _is_degradations(n.func.value):
                return True
        if isinstance(n.func, ast.Name) and n.func.id == "caller_text" and h.name:
            if any(isinstance(a, ast.Name) and a.id == h.name for a in n.args):
                return True
    return False


def _unnoted() -> list[str]:
    """`path::enclosing.qualname::ordinal` of each broad handler that notes nothing; the
    ordinal counts the broad handlers of that function in source order."""
    out: list[str] = []
    for d in _DIRS:
        for path in sorted((REPO_ROOT / d).rglob("*.py")):
            rel = str(path.relative_to(REPO_ROOT))
            if rel.startswith(_EXCLUDED):
                continue
            counts: dict[str, int] = {}

            def visit(node: ast.AST, qual: str, rel: str = rel, counts: dict = counts) -> None:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        visit(child, f"{qual}.{child.name}" if qual else child.name)
                        continue
                    if isinstance(child, ast.ExceptHandler) and _broad(child):
                        q = qual or "<module>"
                        counts[q] = counts.get(q, 0) + 1
                        if not _notes(child):
                            out.append(f"{rel}::{q}::{counts[q]}")
                    visit(child, qual)

            visit(ast.parse(path.read_text()), "")
    return out


def _allowlist() -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw in _ALLOWLIST.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, category = line.split()
        assert key not in entries, f"listed twice: {key}"
        assert category in _CATEGORIES, f"{key}: unknown category {category!r}"
        entries[key] = category
    return entries


def test_every_broad_handler_notes_its_fallback_or_says_why_it_need_not() -> None:
    """A handler that serves a smaller answer calls `degradations.partial`; the rest are
    listed by category. The list only shrinks: an entry whose handler now notes, moved or
    is gone fails until it is removed."""
    found, listed = _unnoted(), _allowlist()
    missing = [k for k in found if k not in listed]
    stale = [k for k in listed if k not in set(found)]
    assert not missing, (
        "broad handlers that note nothing and are not in degraded_unnoted.txt: note the "
        "fallback with degradations.partial, or list it with its category:\n" + "\n".join(missing)
    )
    assert not stale, "degraded_unnoted.txt lists handlers that note or are gone:\n" + "\n".join(
        stale
    )


def _health_notes(tree: ast.AST) -> list[tuple[int, str | None]]:
    """(line, provider literal or None) of each `degradations.note` that feeds provider
    health (no `health=False`)."""
    out: list[tuple[int, str | None]] = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
            continue
        if n.func.attr != "note" or not _is_degradations(n.func.value):
            continue
        health = next((k.value for k in n.keywords if k.arg == "health"), None)
        if isinstance(health, ast.Constant) and health.value is False:
            continue
        first = n.args[0] if n.args else None
        literal = first.value if isinstance(first, ast.Constant) else None
        out.append((n.lineno, literal if isinstance(literal, str) else None))
    return out


def _cleared_by_success(trees: dict[str, ast.AST]) -> set[str]:
    """The provider names a `record_success("<name>")` call clears."""
    names: set[str] = set()
    for tree in trees.values():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "record_success":
                if n.args and isinstance(n.args[0], ast.Constant):
                    names.add(str(n.args[0].value))
    return names


def test_a_fallback_counted_in_provider_health_names_a_provider_a_success_clears() -> None:
    """`ops.incidents` and `/v1/health` list a provider whose last call failed until a
    later success clears it. A note that feeds that state names a provider that also
    records its successes; a store read or a handler's step uses `partial`, or it would
    read failing for the whole window after one fallback."""
    trees = {
        str(p.relative_to(REPO_ROOT)): ast.parse(p.read_text())
        for p in (REPO_ROOT / "server").rglob("*.py")
    }
    cleared = _cleared_by_success(trees)
    bad = [
        f"{rel}:{line} {provider!r}"
        for rel, tree in trees.items()
        for line, provider in _health_notes(tree)
        if provider not in cleared
    ]
    assert not bad, "health-counted notes no success clears (use degradations.partial):\n" + (
        "\n".join(bad)
    )

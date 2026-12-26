"""`authz.claims_reach` judges claims by their own reach: it never sees the working rule,
the request's audience or a namespace's default label, and notes no admission. A
request's read that called it would answer wider than the audience, so every caller is
listed here with its reason: a copy rule owner's kept claims, and the request's own caller
at the label step and on a lapsed removal entry's namespace, whose audience is asked
apart. The request's own decision, `_check_authorized_claims` (the working rule or the
caller's check and the audience's, then the label step), is reached only through the
gate's public forms in `authz.py`, so an authority kept for an owner cannot take the
audience of the request that reads it."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

CALLERS = {
    "server/memory/app/copy_rule_standing.py": (
        "a copy rule keeps running for its owner, decided again by the owner's reach"
    ),
    "server/auth/namespace_labels.py": (
        "the request's own caller: a default label's namespaces are held by its own reach, "
        "never their own labels, and a removal entry's namespace is judged by it before its "
        "label; the request's audience is then asked of each apart"
    ),
}


def _callers(name: str) -> set[str]:
    """The files under `server/` that call a function named `name`."""
    found: set[str] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            called = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if called == name:
                found.add(str(path.relative_to(ROOT)))
    return found


def test_every_caller_of_claims_reach_is_listed() -> None:
    callers = _callers("claims_reach")
    unlisted = callers - set(CALLERS)
    assert not unlisted, (
        f"{sorted(unlisted)} call claims_reach: a request's read takes authz.row_reach, which "
        "keeps to the request's audience; a caller that judges claims without it is listed "
        "here with why"
    )
    assert set(CALLERS) <= callers, "drop a caller that is gone"


def test_the_request_decision_is_called_only_inside_authz() -> None:
    callers = _callers("_check_authorized_claims")
    assert callers == {"server/auth/authz.py"}, (
        f"{sorted(callers - {'server/auth/authz.py'})} call _check_authorized_claims: a "
        "request's check takes authz.check_authorized, and claims_reach takes "
        "authz._check_caller, which no audience narrows"
    )

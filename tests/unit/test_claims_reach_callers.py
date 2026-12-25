"""`authz.claims_reach` decides an authority Loom keeps for its owner, by the owner's own
reach: it never sees the request's audience. A request's read that called it would
answer wider than the audience, so every caller is listed here with its reason. The
request's own decision, `_check_authorized_claims` (the caller's check, then the
audience's), is reached only through the gate's public forms in `authz.py`, so an
authority kept for an owner cannot take the audience of the request that reads it."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

KEPT_AUTHORITY = {
    "server/memory/app/copy_rule_standing.py": (
        "a copy rule keeps running for its owner, decided again by the owner's reach"
    ),
    "server/auth/namespace_labels.py": (
        "a default label's namespaces are held by the caller's own reach, never their own "
        "labels, and a removal entry's namespace is judged by it before its label; the "
        "request's audience is then asked of each apart"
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


def test_every_caller_of_claims_reach_keeps_an_authority() -> None:
    callers = _callers("claims_reach")
    unlisted = callers - set(KEPT_AUTHORITY)
    assert not unlisted, (
        f"{sorted(unlisted)} call claims_reach: a request's read takes authz.row_reach, which "
        "keeps to the request's audience; an authority Loom keeps is listed here with why"
    )
    assert set(KEPT_AUTHORITY) <= callers, "drop a caller that is gone"


def test_the_request_decision_is_called_only_inside_authz() -> None:
    callers = _callers("_check_authorized_claims")
    assert callers == {"server/auth/authz.py"}, (
        f"{sorted(callers - {'server/auth/authz.py'})} call _check_authorized_claims: a "
        "request's check takes authz.check_authorized, and an authority Loom keeps for an "
        "owner takes authz._check_caller, which no audience narrows"
    )

"""`authz.claims_reach` decides an authority Loom keeps for its owner, by the owner's own
reach: it never sees the request's audience. A request's read that called it would
answer wider than the audience, so every caller is listed here with its reason."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

KEPT_AUTHORITY = {
    "server/memory/app/copy_rule_standing.py": (
        "a copy rule keeps running for its owner, decided again by the owner's reach"
    ),
}


def _callers() -> set[str]:
    found: set[str] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name == "claims_reach":
                found.add(str(path.relative_to(ROOT)))
    return found


def test_every_caller_of_claims_reach_keeps_an_authority() -> None:
    unlisted = _callers() - set(KEPT_AUTHORITY)
    assert not unlisted, (
        f"{sorted(unlisted)} call claims_reach: a request's read takes authz.row_reach, which "
        "keeps to the request's audience; an authority Loom keeps is listed here with why"
    )
    assert set(KEPT_AUTHORITY) <= _callers(), "drop a caller that is gone"

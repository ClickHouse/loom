"""Only mirror readiness and session admission read the mirrored sources switch: every
other path that decides whether a mirror is served asks `mirror_readiness.serving()` or
`serving_now()`, so none serves mirrored sources on the switch alone while readiness is not
green."""

from __future__ import annotations

import ast
from pathlib import Path

from server.knowledge.app import mirror_readiness

_ROOT = Path(__file__).resolve().parents[2]
# Readiness itself, and session admission, which follows the operator's setting while
# readiness is not green, since it only asks more of clients.
_READERS = {
    "server/knowledge/app/mirror_readiness.py",
    "server/knowledge/app/session_admission.py",
}


def _reads(tree: ast.AST) -> list[int]:
    """The lines of `tree` that read the switch: as an attribute, or by `getattr`."""
    lines = []
    for node in ast.walk(tree):
        by_attribute = isinstance(node, ast.Attribute) and node.attr == mirror_readiness.SWITCH
        by_getattr = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and any(
                isinstance(a, ast.Constant) and a.value == mirror_readiness.SWITCH
                for a in node.args
            )
        )
        if by_attribute or by_getattr:
            lines.append(node.lineno)
    return lines


def test_no_other_module_reads_the_switch() -> None:
    readers = []
    for path in sorted((_ROOT / "server").rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel in _READERS or mirror_readiness.SWITCH not in text:
            continue
        readers += [f"{rel}:{line}" for line in _reads(ast.parse(text, rel))]
    assert readers == [], "read mirror_readiness.serving() or serving_now() instead"


def test_the_scan_finds_each_form_of_read() -> None:
    source = (
        "settings.knowledge_mirrored_sources_enabled\n"
        "getattr(settings, 'knowledge_mirrored_sources_enabled')\n"
        "knowledge_mirrored_sources_enabled: bool = False\n"
    )
    assert _reads(ast.parse(source)) == [1, 2]
    for rel in _READERS:
        assert _reads(ast.parse((_ROOT / rel).read_text(encoding="utf-8"))), rel

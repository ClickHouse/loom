"""Both storage authorities admit a memory write through one function, so the checks
run in one order and a check added later cannot be added to one authority only."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from server.memory import store
from server.memory.domain.admission import admit
from server.memory.domain.proposal_review import enforce_review, reviewed_changes
from server.memory.domain.suite_gate import SuiteAnswer
from server.memory.store.rows import identity_key
from tests.unit.test_memory_verify import _row

ROOT = Path(__file__).resolve().parents[2]
WRITE_FENCE = ROOT / "server/memory/store/write_fence.py"
PG_MEMORY = ROOT / "server/memory/store/pg_memory.py"
ADMISSION = ROOT / "server/memory/domain/admission.py"
PROPOSAL_REVIEW = ROOT / "server/memory/domain/proposal_review.py"


def function(path: Path, name: str) -> ast.AsyncFunctionDef:
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{path.name} defines no {name}")


def calls(node: ast.AST, name: str) -> list[ast.Call]:
    """Every call of `name`, as a bare name or as an attribute, in source order."""
    found = [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Name) and n.func.id == name)
            or (isinstance(n.func, ast.Attribute) and n.func.attr == name)
        )
    ]
    return sorted(found, key=lambda n: (n.lineno, n.col_offset))


def test_both_commit_functions_call_admit() -> None:
    """Fails when a commit function drops its admission, or when the ClickHouse one
    admits after it marked its holders as owing an insert."""
    checked_write = function(WRITE_FENCE, "checked_write")
    commit_versions = function(PG_MEMORY, "commit_versions")
    assert len(calls(checked_write, "admit")) == 1
    assert len(calls(commit_versions, "admit")) == 1
    marks = calls(checked_write, "mark")
    assert marks, "checked_write no longer marks its holders"
    assert calls(checked_write, "admit")[0].lineno < marks[0].lineno


def test_nothing_but_admit_calls_enforce_review() -> None:
    """Fails when a module calls or imports the permit check beside the admission: a
    second caller is a second order of the checks."""
    offenders: list[str] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        if path in (ADMISSION, PROPOSAL_REVIEW):
            continue
        tree = ast.parse(path.read_text())
        imported = any(
            isinstance(n, ast.ImportFrom) and any(a.name == "enforce_review" for a in n.names)
            for n in ast.walk(tree)
        )
        if imported or calls(tree, "enforce_review"):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []
    assert calls(ast.parse(ADMISSION.read_text()), "enforce_review")


def _review_cases() -> list[tuple[str, dict[str, Any], dict[Any, Any], bool]]:
    """(name, row, heads, refused) for the permit's refusing and passing cases."""
    unreviewed = _row(status="proposed", requires_review=True)
    flagged = _row(status="superseded", requires_review=True)
    corrected = _row(status="rejected", requires_review=False)
    return [
        (
            "an unreviewed head activated",
            store.build_memory_version_row(
                unreviewed, status="active", version=unreviewed.version + 1
            ),
            {identity_key(unreviewed): unreviewed},
            True,
        ),
        (
            "a pending flag dropped",
            store.build_memory_version_row(
                flagged, status="active", requires_review=0, version=flagged.version + 1
            ),
            {identity_key(flagged): flagged},
            True,
        ),
        (
            "a rejected established fact corrected",
            store.build_memory_version_row(corrected, status="active", value="corrected"),
            {identity_key(corrected): corrected},
            False,
        ),
    ]


@pytest.mark.parametrize("case", _review_cases(), ids=lambda c: c[0])
def test_admit_refuses_what_enforce_review_refuses(
    case: tuple[str, dict[str, Any], dict[Any, Any], bool],
) -> None:
    """Fails when the admission passes a row the permit check refuses, or refuses one
    it passes. The suite answer names no pair of a required suite, so only the permit
    decides."""
    _, row, heads, refused = case
    answer = _uncovered(row)
    if refused:
        with pytest.raises(PermissionError):
            enforce_review([row], heads)
        with pytest.raises(PermissionError, match="independent human administrator"):
            admit([row], heads, writer="human:test", rules={}, suite=answer)
    else:
        enforce_review([row], heads)
        admit([row], heads, writer="human:test", rules={}, suite=answer)


def test_admit_passes_a_permitted_reviewed_change() -> None:
    """Fails when the admission refuses the one write a reviewer's permit allows."""
    head = _row(status="proposed", requires_review=True)
    accepted = store.build_memory_version_row(
        head, status="active", requires_review=0, version=head.version + 1
    )
    heads = {identity_key(head): head}
    with pytest.raises(PermissionError):
        admit([accepted], heads, writer="human:test", rules={}, suite=_uncovered(accepted))
    with reviewed_changes([head], [accepted]):
        enforce_review([accepted], heads)
        admit([accepted], heads, writer="human:test", rules={}, suite=_uncovered(accepted))


def test_an_empty_batch_is_admitted() -> None:
    admit([], {}, writer="human:test", rules={}, suite=SuiteAnswer())


def test_the_docstring_states_the_order() -> None:
    """Fails when the admission's docstring stops naming its three checks in order:
    the permit, the review rule, the required suite."""
    doc = admit.__doc__ or ""
    permit = doc.index("pending-content permit")
    rule = doc.index("review rule")
    suite = doc.index("required regression suite")
    assert permit < rule < suite


def test_a_check_is_a_required_keyword() -> None:
    """Fails when a check becomes optional: a commit function that left it out would
    pass its tests and skip the check on every write."""
    with pytest.raises(TypeError):
        admit([], {})  # type: ignore[call-arg]


def _uncovered(row: dict[str, Any]) -> SuiteAnswer:
    """An answer that every content of the row's key is covered by no required suite."""
    from server.memory.domain import suite_gate

    return SuiteAnswer(answered=frozenset(suite_gate.pairs([row])))

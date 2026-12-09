"""The workflow expression evaluator answers as GitHub does for the operators the
workflows here use, and names where it does not."""

from __future__ import annotations

import pytest

from tests.unit.workflow_expressions import expression_value

OUTPUTS = {("lite", "outputs.engine_published"): "false", ("lite", "result"): "success"}
INPUTS = {"inputs.release": True, "github.event_name": "push", "inputs.dry_run": None}
CONTEXT = {"N": lambda job, field: OUTPUTS.get((job, field), ""), "C": INPUTS.__getitem__}


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # `&&` and `||` answer one of their operands, not a bool.
        ("${{ inputs.release && '--release' || '' }}", "--release"),
        ("${{ inputs.dry_run && 'x' || 'y' }}", "y"),
        ("inputs.dry_run && 'x'", None),
        # needs.X.result and needs.X.outputs.Y read through N; a missing one is ''.
        ("needs.lite.outputs.engine_published == 'false'", True),
        ("needs.lite.result == 'success' && needs.other.result", ""),
        # `!=` stays a comparison; a lone `!` negates.
        ("github.event_name != 'workflow_dispatch'", True),
        ("!cancelled() && !inputs.dry_run", True),
    ],
)
def test_an_expression_answers_its_value(expression: str, value: object) -> None:
    assert expression_value(expression, CONTEXT) == value


def test_a_negated_comparison_differs_from_github() -> None:
    # GitHub reads `!a == b` as `(!a) == b`, false here; Python's `not` binds looser.
    assert expression_value("!inputs.release == 'x'", CONTEXT) is True

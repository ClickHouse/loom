"""A closed pull request retires its CI without taking a branch's slot."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.unit.workflow_expressions import expression_value

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
_CI = yaml.load(_WORKFLOW.read_text(), Loader=yaml.BaseLoader)


@pytest.mark.parametrize(
    ("event", "ref", "attempt", "expected"),
    [
        ("pull_request", "refs/pull/42/merge", "1", "ci-refs/pull/42/merge"),
        # On merge github.ref names the base branch. Keep the pull request's group.
        ("pull_request", "refs/heads/main", "1", "ci-refs/pull/42/merge"),
        ("push", "refs/heads/main", "1", "ci-refs/heads/main"),
        ("push", "refs/heads/release/1.2", "1", "ci-refs/heads/release/1.2"),
        ("push", "refs/heads/main", "2", "ci-abc"),
        ("workflow_dispatch", "refs/heads/main", "1", "ci-abc"),
    ],
)
def test_only_pull_requests_cancel_the_previous_run_in_their_group(
    event: str, ref: str, attempt: str, expected: str
) -> None:
    values = {
        "github.workflow": _CI["name"],
        "github.event_name": event,
        "github.event": SimpleNamespace(number=42 if event == "pull_request" else None),
        "github.ref": ref,
        "github.sha": "abc",
        "github.run_attempt": attempt,
        "github.format": str.format,
    }
    context = {"N": None, "C": values.__getitem__}

    def render(match: re.Match[str]) -> str:
        # Expose the workflow's format function through the evaluator's context.
        expression = " ".join(match[1].split()).replace("format(", "github.format(")
        return str(expression_value(expression, context))

    concurrency = _CI["concurrency"]
    group = re.sub(r"\${{(.*?)}}", render, concurrency["group"], flags=re.DOTALL)
    assert group == expected
    assert expression_value(concurrency["cancel-in-progress"], context) is (event == "pull_request")


@pytest.mark.parametrize(
    ("action", "runs"),
    [("closed", False), ("opened", True), ("synchronize", True), ("reopened", True), (None, True)],
)
def test_only_a_close_skips_validation_and_all_its_dependents(
    action: str | None, runs: bool
) -> None:
    trigger = _CI["on"]["pull_request"]
    assert set(trigger["types"]) == {"opened", "synchronize", "reopened", "closed"}
    jobs = _CI["jobs"]
    context = {"github.event": SimpleNamespace(action=action)}
    assert (
        expression_value(jobs["validate-ref"]["if"], {"N": None, "C": context.__getitem__}) is runs
    )
    for job in jobs.values():
        if job is jobs["validate-ref"]:
            continue
        assert "validate-ref" in job["needs"]
        condition = job.get("if", "")
        if "cancelled()" in condition or "always()" in condition:
            assert "needs.validate-ref.result == 'success'" in condition

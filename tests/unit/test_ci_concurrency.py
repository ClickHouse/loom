"""A closed pull request retires its CI without taking a branch's slot."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.unit.workflow_expressions import expression_value

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
_CI = yaml.load(_WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_closing_a_pull_request_retires_only_its_own_run() -> None:
    trigger = _CI["on"]["pull_request"]
    assert set(trigger["types"]) == {"opened", "synchronize", "reopened", "closed"}
    # On merge github.ref names the base branch. The group must still be the PR's.
    concurrency = _CI["concurrency"]
    assert (
        "github.event_name == 'pull_request' && format('refs/pull/{0}/merge', github.event.number)"
        in concurrency["group"]
    )
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


@pytest.mark.parametrize(
    ("action", "runs"),
    [("closed", False), ("opened", True), ("synchronize", True), ("reopened", True), (None, True)],
)
def test_only_a_close_skips_validation_and_all_its_dependents(
    action: str | None, runs: bool
) -> None:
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

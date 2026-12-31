"""A closed pull request retires its CI without taking a branch's slot."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.unit.workflow_expressions import expression_value

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
_CI = yaml.load((_WORKFLOWS / "ci.yml").read_text(), Loader=yaml.BaseLoader)
_CLOSE = yaml.load((_WORKFLOWS / "ci-pr-closed.yml").read_text(), Loader=yaml.BaseLoader)


@pytest.mark.parametrize(
    ("event", "ref", "attempt", "expected"),
    [
        ("pull_request", "refs/pull/42/merge", "1", "ci-refs/pull/42/merge"),
        ("pull_request_target", "refs/heads/main", "1", "ci-refs/pull/42/merge"),
        ("push", "refs/heads/main", "1", "ci-refs/heads/main"),
        ("push", "refs/heads/release/1.2", "1", "ci-refs/heads/release/1.2"),
        ("push", "refs/heads/main", "2", "ci-abc"),
        ("workflow_dispatch", "refs/heads/main", "1", "ci-abc"),
    ],
)
def test_only_pull_requests_cancel_the_previous_run_in_their_group(
    event: str, ref: str, attempt: str, expected: str
) -> None:
    workflow = _CLOSE if event == "pull_request_target" else _CI
    values = {
        "github.workflow": workflow["name"],
        "github.event_name": event,
        "github.event": SimpleNamespace(number=42),
        "github.ref": ref,
        "github.sha": "abc",
        "github.run_attempt": attempt,
    }
    context = {"N": None, "C": values.__getitem__}

    def render(match: re.Match[str]) -> str:
        return str(expression_value(match[1], context))

    concurrency = workflow["concurrency"]
    group = re.sub(r"\${{(.*?)}}", render, concurrency["group"])
    assert group == expected
    if workflow is _CLOSE:
        assert concurrency["cancel-in-progress"] == "true"
    else:
        assert expression_value(concurrency["cancel-in-progress"], context) is (
            event == "pull_request"
        )


def test_close_uses_only_the_pr_number_and_runs_no_code() -> None:
    assert _CLOSE["on"] == {
        "pull_request_target": {
            "types": ["closed"],
            "branches": _CI["on"]["pull_request"]["branches"],
        }
    }
    assert _CLOSE["permissions"] == {}
    assert list(_CLOSE["jobs"]) == ["retire"]
    job = _CLOSE["jobs"]["retire"]
    values = {"github.event": SimpleNamespace(action="closed")}
    assert expression_value(job["if"], {"N": None, "C": values.__getitem__}) is False
    assert job["steps"] == [{"run": "exit 1"}]
    assert "permissions" not in job

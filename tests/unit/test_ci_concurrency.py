"""CI groups retire stale checks while preserving release builds."""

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


@pytest.mark.parametrize(
    ("event", "ref", "attempt", "message", "group"),
    [
        ("push", "refs/heads/main", "1", "Update docs (#2)", "refs/heads/main"),
        ("push", "refs/heads/main", "1", "Change the server (#3)", "refs/heads/main"),
        ("push", "refs/heads/main", "1", "Release 1.5.0", "abc"),
        ("push", "refs/heads/main", "1", "Release 1.5.0 (#4)\n\nDetails", "abc"),
        ("push", "refs/heads/main", "1", "", "abc"),
        ("push", "refs/heads/main", "2", "Change the server (#3)", "abc"),
        ("push", "refs/heads/release/1.5", "1", "Backport", "abc"),
        ("schedule", "refs/heads/main", "1", "", "abc"),
        ("workflow_dispatch", "refs/heads/main", "1", "", "abc"),
        ("pull_request", "refs/pull/42/merge", "1", "", "refs/pull/42/merge"),
    ],
)
def test_docker_smoke_groups_only_ordinary_main_pushes_by_branch(
    event: str, ref: str, attempt: str, message: str, group: str
) -> None:
    workflow = yaml.load((_WORKFLOWS / "docker-smoke.yml").read_text(), Loader=yaml.BaseLoader)
    values = {
        "github.event_name": event,
        "github.ref": ref,
        "github.run_attempt": attempt,
        "github.event": SimpleNamespace(head_commit=SimpleNamespace(message=message)),
        "github.sha": "abc",
    }
    context = {"N": None, "C": values.__getitem__}
    policy = workflow["concurrency"]
    rendered = re.sub(
        r"\${{(.*?)}}", lambda m: str(expression_value(m[1], context)), policy["group"]
    )
    assert rendered == f"docker-smoke-{group}"
    assert expression_value(policy["cancel-in-progress"], context) is (event == "pull_request")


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

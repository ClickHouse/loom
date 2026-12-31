"""Retire only the unfinished checks of closed PRs and superseded commits."""

from __future__ import annotations

import json
import re
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts.ops import pr_cleanup
from tests.unit.workflow_expressions import expression_value

ROOT = Path(__file__).resolve().parents[2]

REPO = {"id": 10, "owner": {"login": "contributor"}}
HEAD = {"repo": REPO, "ref": "fix/a&b", "sha": "abc"}
CLOSED = {"number": 42, "state": "closed", "head": HEAD}
RUN = {
    "id": 1,
    "event": "pull_request",
    "status": "in_progress",
    "conclusion": None,
    "head_branch": HEAD["ref"],
    "head_repository": REPO,
    "head_sha": HEAD["sha"],
    "pull_requests": [{"number": 42}],
}


class Github:
    def __init__(self, *runs: dict[str, Any]) -> None:
        self.runs = runs
        self.prs = [CLOSED]
        self.state = "closed"
        self.head = HEAD
        self.lookups = 0
        self.posts: list[str] = []
        self.queries: list[dict[str, list[str]]] = []

    def __call__(self, path: str, *, method: str = "GET") -> Any:
        if method == "POST":
            self.posts.append(path)
            return None
        query = parse_qs(urlsplit(path).query)
        if path.startswith("actions/runs?"):
            assert not self.posts
            self.queries.append(query)
            rows = [r for r in self.runs if "status" not in query or r["status"] in query["status"]]
            if "head_sha" in query:
                rows = [r for r in rows if r["head_sha"] in query["head_sha"]]
            start = (int(query["page"][0]) - 1) * 100
            return {"workflow_runs": rows[start : start + 100]}
        if path.startswith("pulls?"):
            assert query["head"] == ["contributor:fix/a&b"]
            return self.prs
        assert path == "pulls/42"
        self.lookups += 1
        return {"state": self.state, "head": self.head, "merge_commit_sha": "merge"}


def test_close_only_cancels_this_pull_requests_unfinished_checks() -> None:
    api = Github(
        RUN,
        dict(RUN, id=2, event="dynamic", head_branch="refs/pull/42/head"),
        dict(RUN, id=3, status="completed", conclusion="success"),
        dict(RUN, id=4, pull_requests=[{"number": 43}]),
        dict(RUN, id=5, pull_requests=[{"number": 42}, {"number": 43}]),
        dict(RUN, id=6, event="dynamic", head_branch="refs/heads/main"),
        dict(RUN, id=7, event="dynamic", head_branch="refs/pull/420/head"),
        dict(RUN, id=9, path=".github/workflows/pr-cleanup.yml"),
        *(
            dict(RUN, id=8, event=e)
            for e in ("push", "workflow_dispatch", "pull_request_target", "schedule")
        ),
    )
    pr_cleanup.cleanup(api, CLOSED)
    assert api.queries == [{"head_sha": ["abc"], "page": ["1"], "per_page": ["100"]}]
    assert api.posts == ["actions/runs/1/cancel", "actions/runs/2/cancel"]


def test_unlinked_run_needs_one_matching_closed_head_with_no_open_sibling() -> None:
    run = dict(RUN, pull_requests=[])
    api = Github(run)
    pr_cleanup.cleanup(api, CLOSED)
    assert api.posts == ["actions/runs/1/cancel"]
    for candidates in (
        [],
        [dict(CLOSED, head=dict(HEAD, repo={"id": 99}))],
        [dict(CLOSED, head=dict(HEAD, sha="def"))],
        [dict(CLOSED, head=dict(HEAD, ref="other"))],
        [CLOSED, dict(CLOSED, number=43)],
        [CLOSED, dict(CLOSED, state="open", number=43)],
    ):
        api = Github(run)
        api.prs = candidates
        pr_cleanup.cleanup(api, CLOSED)
        assert not api.posts


def test_sweep_includes_reruns_and_paginates_before_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    api = Github(
        *([dict(RUN, event="push")] * 100),
        dict(RUN, id=2, run_attempt=2),
        dict(RUN, id=3, status="queued", pull_requests=[]),
        dict(RUN, id=4, status="pending"),
        dict(RUN, id=5, path=".github/workflows/pr-cleanup.yml"),
    )
    pr_cleanup.main(api)
    assert set(api.posts) == {f"actions/runs/{i}/cancel" for i in (2, 3, 4)}


def test_delayed_close_cannot_cancel_a_reopened_pull_request() -> None:
    api = Github(RUN, dict(RUN, id=2, pull_requests=[]))
    api.state = "open"
    pr_cleanup.cleanup(api, CLOSED)
    assert not api.posts
    assert api.lookups == 1


def test_reopen_while_cancelling_stops_later_cancellations() -> None:
    api = Github(RUN, dict(RUN, id=2), dict(RUN, id=3))

    def reopen(path: str, *, method: str = "GET") -> Any:
        if method == "POST":
            api.state = "open"
        return api(path, method=method)

    pr_cleanup.cleanup(reopen, CLOSED)
    assert api.posts == ["actions/runs/1/cancel"]
    assert api.lookups == 2


def test_concurrent_completion_does_not_block_other_cancellations() -> None:
    api = Github(RUN, dict(RUN, id=2))

    def race(path: str, *, method: str = "GET") -> Any:
        if path == "actions/runs/1/cancel":
            raise HTTPError(path, 409, "completed", HTTPMessage(), None)
        return api(path, method=method)

    pr_cleanup.cleanup(race, CLOSED)
    assert api.posts == ["actions/runs/2/cancel"]


def test_sweep_keeps_current_checks_and_cancels_stale_fork_reruns() -> None:
    api = Github(
        RUN,
        # A different repository at the same commit cannot shield the next run.
        dict(RUN, id=8, head_sha="old", head_repository={"id": 99}),
        dict(RUN, id=2, head_sha="old", run_attempt=2, pull_requests=[]),
        dict(RUN, id=3, head_sha="previous", status="queued"),
        dict(RUN, id=4, head_sha="merge"),
        dict(RUN, id=5, head_sha="earlier", event="dynamic", head_branch="refs/pull/42/head"),
        dict(RUN, id=6, head_sha="unknown", head_repository=None),
        dict(RUN, id=7, head_sha="other", head_branch="other"),
        dict(RUN, id=9, head_sha="old", path=".github/workflows/pr-cleanup.yml"),
    )
    api.state = "open"
    api.prs = [dict(CLOSED, state="open")]
    pr_cleanup.cleanup(api, None)
    assert set(api.posts) == {f"actions/runs/{i}/cancel" for i in (2, 3, 5)}


def test_sweep_skips_an_ambiguous_fork_branch() -> None:
    api = Github(dict(RUN, head_sha="old", pull_requests=[]))
    api.state = "open"
    api.prs = [dict(CLOSED, number=n, state="open") for n in (42, 43)]
    pr_cleanup.cleanup(api, None)
    assert not api.posts


def test_restoring_an_older_commit_stops_its_cancellations() -> None:
    api = Github(RUN, dict(RUN, id=2))
    api.state = "open"
    api.head = dict(HEAD, sha="new")

    def restore(path: str, *, method: str = "GET") -> Any:
        if method == "POST":
            api.head = HEAD
        return api(path, method=method)

    pr_cleanup.cleanup(restore, None)
    assert api.posts == ["actions/runs/1/cancel"]
    assert api.lookups == 2


def test_synchronize_targets_the_previous_commit_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    event = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    api = Github(
        RUN,
        dict(RUN, id=2, head_sha="old"),
        dict(RUN, id=3, head_sha="old", pull_requests=[{"number": 43}]),
        dict(RUN, id=4, head_sha="older"),
    )
    api.state = "open"
    for source, previous in (
        ("contributor/loom", "old"),
        (pr_cleanup.REPO, ""),
        (pr_cleanup.REPO, "old"),
    ):
        head = dict(HEAD, repo=dict(REPO, full_name=source))
        payload = {
            "action": "synchronize",
            "before": previous,
            "pull_request": dict(CLOSED, state="open", head=head),
        }
        event.write_text(json.dumps(payload))
        assert not api.queries
        pr_cleanup.main(api)
    assert api.queries == [{"head_sha": ["old"], "page": ["1"], "per_page": ["100"]}]
    assert api.posts == ["actions/runs/2/cancel"]


def test_cleanup_event_only_queries_same_repository_closures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    event = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    api = Github(RUN)
    for action, repo in (
        ("closed", None),
        ("closed", "contributor/loom"),
        ("reopened", "ClickHouse/loom"),
        ("closed", "ClickHouse/loom"),
    ):
        head = dict(HEAD, repo={"full_name": repo} if repo else None)
        payload = {"action": action, "pull_request": dict(CLOSED, head=head)}
        event.write_text(json.dumps(payload))
        assert not api.queries
        pr_cleanup.main(api)
    assert api.queries == [{"head_sha": ["abc"], "page": ["1"], "per_page": ["100"]}]
    assert api.posts == ["actions/runs/1/cancel"]


def test_cleanup_runs_only_the_trusted_script() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/pr-cleanup.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(workflow["on"]) == {"pull_request", "schedule"}
    assert workflow["on"]["pull_request"] == {"types": ["closed", "synchronize"]}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["cleanup"]
    assert job["permissions"] == {"contents": "read", "actions": "write", "pull-requests": "read"}
    checkout, execute = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {
        "ref": "refs/heads/main",
        "sparse-checkout": "/scripts/ops/pr_cleanup.py",
        "sparse-checkout-cone-mode": "false",
        "persist-credentials": "false",
    }
    assert execute["run"] == "python3 -I scripts/ops/pr_cleanup.py"


def test_fork_closures_retire_checks_without_a_write_job() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/pr-cleanup.yml").read_text(), Loader=yaml.BaseLoader
    )
    jobs = workflow["jobs"]
    assert set(jobs) == {"cleanup", "retire"}
    assert "permissions" not in jobs["retire"]
    assert "secrets" not in jobs["retire"]

    def runs(
        job: str, event: str, head: str, *, repo: str = "ClickHouse/loom", action: str = "closed"
    ) -> bool:
        source = SimpleNamespace(repo=SimpleNamespace(full_name=head))
        payload = SimpleNamespace(pull_request=SimpleNamespace(head=source), action=action)
        values = {
            "github.repository": repo,
            "github.event": payload,
            "github.event_name": event,
            "github.run_attempt": "1",
        }
        return bool(expression_value(jobs[job]["if"], {"N": None, "C": values.__getitem__}))

    for head in ("contributor/loom", ""):
        assert runs("retire", "pull_request", head)
        assert not runs("cleanup", "pull_request", head)
        assert not runs("cleanup", "pull_request", head, action="synchronize")
    assert not runs("retire", "pull_request", "ClickHouse/loom", action="synchronize")
    assert runs("cleanup", "pull_request", "ClickHouse/loom", action="synchronize")
    assert runs("cleanup", "pull_request", "ClickHouse/loom")
    assert runs("cleanup", "schedule", "")
    assert not runs("cleanup", "schedule", "", repo="contributor/loom")
    assert not runs("retire", "schedule", "")


def test_edits_only_run_contract_checks_on_open_pull_requests() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/stable-contracts.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert "edited" in workflow["on"]["pull_request"]["types"]
    for state in ("open", "closed"):
        event = SimpleNamespace(action="edited", pull_request=SimpleNamespace(state=state))
        context = {"github.event": event}
        for job in workflow["jobs"].values():
            assert expression_value(job["if"], {"N": None, "C": context.__getitem__}) is (
                state == "open"
            )


def _concurrency_group(
    workflow: dict[str, Any], event: str, prefix: str = "", *, merged: bool = False
) -> str:
    values = {
        "github.workflow": workflow["name"],
        "github.event": SimpleNamespace(number=42),
        "github.event_name": event,
        "github.ref": "refs/pull/42/merge"
        if event == "pull_request" and not merged
        else "refs/heads/main",
        "github.sha": "abc",
        "github.run_attempt": "1",
        "inputs.prefix": prefix,
        "inputs.dry_run": False,
        "inputs.release": False,
    }

    def render(match: re.Match[str]) -> str:
        return str(expression_value(match[1], {"N": None, "C": values.__getitem__}))

    return re.sub(r"\${{(.*?)}}", render, workflow["concurrency"]["group"])


@pytest.mark.parametrize("merged", [False, True])
def test_close_takes_every_pull_request_group_without_running_code(merged: bool) -> None:
    directory = ROOT / ".github/workflows"
    workflows = {
        path.name: yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for path in directory.glob("*.yml")
    }
    listener = workflows["pr-cleanup.yml"]
    assert "concurrency" not in listener
    assert "concurrency" in listener["jobs"]["cleanup"]
    job = listener["jobs"]["retire"]
    assert "needs" not in job and "concurrency" not in job
    assert job["uses"] == "./.github/workflows/pr-retire.yml"
    assert job["with"] == {"prefix": "${{ matrix.prefix }}"}
    assert job["if"] == (
        "github.event_name == 'pull_request' && github.event.action == 'closed' "
        "&& github.run_attempt == '1'"
    )
    assert job["strategy"]["fail-fast"] == "false"
    called = workflows["pr-retire.yml"]
    assert set(called["on"]) == {"workflow_call"}
    assert called["concurrency"]["cancel-in-progress"] == "true"
    assert called["permissions"] == {}
    assert list(called["jobs"]) == ["retire"]
    assert called["jobs"]["retire"]["if"] == "github.event.action != 'closed'"
    assert called["jobs"]["retire"]["steps"] == [{"run": "exit 1"}]
    groups = [
        _concurrency_group(called, "pull_request", prefix, merged=merged)
        for prefix in job["strategy"]["matrix"]["prefix"]
    ]
    groups.append(_concurrency_group(workflows["ci-pr-closed.yml"], "pull_request_target"))
    assert sorted(groups) == sorted(
        _concurrency_group(w, "pull_request")
        for w in workflows.values()
        if "pull_request" in w["on"] and w is not listener
    )
    assert all("-refs/pull/42/merge" in group for group in groups)

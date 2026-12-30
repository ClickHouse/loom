"""Closing a pull request must only retire its own unfinished checks."""

from __future__ import annotations

import importlib.util
from http.client import HTTPMessage
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("pr_cleanup", ROOT / ".github/scripts/pr_cleanup.py")
assert SPEC is not None and SPEC.loader is not None
CLEANUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLEANUP)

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
            start = (int(query["page"][0]) - 1) * 100
            return {"workflow_runs": rows[start : start + 100]}
        if path.startswith("pulls?"):
            assert query["head"] == ["contributor:fix/a&b"]
            return self.prs
        assert path == "pulls/42"
        self.lookups += 1
        return {"state": self.state}


def test_close_only_cancels_this_pull_requests_unfinished_checks() -> None:
    api = Github(
        RUN,
        dict(RUN, id=2, event="dynamic", head_branch="refs/pull/42/head"),
        dict(RUN, id=3, status="completed", conclusion="success"),
        dict(RUN, id=4, pull_requests=[{"number": 43}]),
        dict(RUN, id=5, pull_requests=[{"number": 42}, {"number": 43}]),
        dict(RUN, id=6, event="dynamic", head_branch="refs/heads/main"),
        dict(RUN, id=7, event="dynamic", head_branch="refs/pull/420/head"),
        *(
            dict(RUN, id=8, event=e)
            for e in ("push", "workflow_dispatch", "pull_request_target", "schedule")
        ),
    )
    CLEANUP.cleanup(api, CLOSED)
    assert api.queries == [{"head_sha": ["abc"], "page": ["1"], "per_page": ["100"]}]
    assert api.posts == ["actions/runs/1/cancel", "actions/runs/2/cancel"]


def test_unlinked_run_needs_one_matching_closed_head_with_no_open_sibling() -> None:
    run = dict(RUN, pull_requests=[])
    api = Github(run)
    CLEANUP.cleanup(api, CLOSED)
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
        CLEANUP.cleanup(api, CLOSED)
        assert not api.posts


def test_sweep_includes_reruns_and_paginates_before_cancelling() -> None:
    api = Github(
        *([dict(RUN, event="push")] * 100),
        dict(RUN, id=2, run_attempt=2),
        dict(RUN, id=3, status="queued", pull_requests=[]),
        dict(RUN, id=4, status="pending"),
    )
    CLEANUP.cleanup(api, None)
    assert set(api.posts) == {f"actions/runs/{i}/cancel" for i in (2, 3, 4)}


def test_delayed_close_cannot_cancel_a_reopened_pull_request() -> None:
    api = Github(RUN, dict(RUN, id=2, pull_requests=[]))
    api.state = "open"
    CLEANUP.cleanup(api, CLOSED)
    assert not api.posts
    assert api.lookups == 1


def test_reopen_while_cancelling_stops_later_cancellations() -> None:
    api = Github(RUN, dict(RUN, id=2), dict(RUN, id=3))

    def reopen(path: str, *, method: str = "GET") -> Any:
        if method == "POST":
            api.state = "open"
        return api(path, method=method)

    CLEANUP.cleanup(reopen, CLOSED)
    assert api.posts == ["actions/runs/1/cancel"]
    assert api.lookups == 2


def test_concurrent_completion_does_not_block_other_cancellations() -> None:
    api = Github(RUN, dict(RUN, id=2))

    def race(path: str, *, method: str = "GET") -> Any:
        if path == "actions/runs/1/cancel":
            raise HTTPError(path, 409, "completed", HTTPMessage(), None)
        return api(path, method=method)

    CLEANUP.cleanup(race, CLOSED)
    assert api.posts == ["actions/runs/2/cancel"]


def test_cleanup_runs_only_the_trusted_script() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/pr-cleanup.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(workflow["on"]) == {"pull_request_target", "schedule"}
    assert workflow["on"]["pull_request_target"] == {"types": ["closed"]}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["cleanup"]
    assert job["permissions"] == {"contents": "read", "actions": "write", "pull-requests": "read"}
    checkout, execute = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {
        "ref": "refs/heads/main",
        "sparse-checkout": "/.github/scripts/pr_cleanup.py",
        "sparse-checkout-cone-mode": "false",
        "persist-credentials": "false",
    }
    assert execute["run"] == "python3 -I .github/scripts/pr_cleanup.py"

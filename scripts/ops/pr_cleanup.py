"""Retire unfinished checks whose pull request is still closed."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO = "ClickHouse/loom"
ACTIVE = ("in_progress", "pending", "queued", "waiting", "requested")
Record = dict[str, Any]
Api = Callable[..., Any]


def github(path: str, *, method: str = "GET") -> Any:
    request = Request(
        f"https://api.github.com/repos/{REPO}/{path}",
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        },
    )
    with urlopen(request, timeout=20) as response:
        return json.load(response) if method == "GET" else None


def pages(api: Api, path: str, **filters: str) -> Iterator[Record]:
    page = 1
    while True:
        query = urlencode(dict(filters, per_page=100, page=page))
        data = api(f"{path}?{query}")
        rows = data["workflow_runs"] if path == "actions/runs" else data
        yield from rows
        if len(rows) < 100 or (path == "actions/runs" and page == 10):
            return
        page += 1


def branch_pr(api: Api, owner: str, repo_id: int, branch: str, sha: str) -> int | None:
    # Runs from forks and merged PRs can have an empty pull_requests list.
    matches = []
    for pr in pages(api, "pulls", state="all", head=f"{owner}:{branch}"):
        head = pr["head"]
        if (head["repo"] or {}).get("id") != repo_id or head["ref"] != branch:
            continue
        if pr["state"] != "closed":
            return None
        if head["sha"] == sha:
            matches.append(int(pr["number"]))
    return matches[0] if len(matches) == 1 else None


def pull_number(run: Record, resolve: Callable[..., int | None]) -> int | None:
    if run["event"] == "dynamic":
        match = re.fullmatch(r"refs/pull/([0-9]+)/head", run["head_branch"] or "")
        return int(match[1]) if match else None
    # The close listener is itself a pull_request run for the same head.
    if run["event"] != "pull_request" or run.get("path") == ".github/workflows/pr-cleanup.yml":
        return None
    linked = run["pull_requests"]
    if linked:
        return int(linked[0]["number"]) if len(linked) == 1 else None
    repo = run["head_repository"]
    if not repo or not run["head_branch"]:
        return None
    return resolve(repo["owner"]["login"], repo["id"], run["head_branch"], run["head_sha"])


def cleanup(api: Api, closed: Record | None) -> None:
    # Finish pagination before cancelling anything. Each cancellation moves
    # subsequent runs up a page in a status-filtered listing.
    filters = [{"head_sha": closed["head"]["sha"]}] if closed else [{"status": s} for s in ACTIVE]
    resolve = cache(lambda *args: branch_pr(api, *args))
    candidates: dict[int, int] = {}
    for query in filters:
        for run in pages(api, "actions/runs", **query):
            if run["status"] not in ACTIVE or run["conclusion"] is not None:
                continue
            number = pull_number(run, resolve)
            if number and (closed is None or number == closed["number"]):
                candidates[int(run["id"])] = number

    # An open PR can have dozens of checks. Skip it after one lookup, but
    # never cache a closed state across cancellations in case it reopens.
    open_pulls: set[int] = set()
    for run_id, number in candidates.items():
        if number in open_pulls:
            continue
        if api(f"pulls/{number}")["state"] != "closed":
            open_pulls.add(number)
            continue
        try:
            api(f"actions/runs/{run_id}/cancel", method="POST")
        except HTTPError as error:
            if error.code != 409:
                raise
            print(f"Run {run_id} no longer accepts cancellation")
        else:
            print(f"Requested cancellation of run {run_id} for closed PR {number}")


def main(api: Api) -> None:
    event = os.environ["GITHUB_EVENT_NAME"]
    if event == "schedule":
        cleanup(api, None)
    elif event == "pull_request":
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        pr = payload.get("pull_request") or {}
        source = (pr.get("head") or {}).get("repo") or {}
        if payload.get("action") == "closed" and source.get("full_name") == REPO:
            cleanup(api, pr)


if __name__ == "__main__":
    main(github)

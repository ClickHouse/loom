"""Every setup action on the release path whose default caches sets the input that turns caching off.

An action's default is no guarantee: setup-uv's `auto` restores and saves a cache
on a manual dispatch, and setup-node caches once a root package.json names npm.
The release path is release.yml and every local workflow it calls, found by
walking each job's `uses:`, so a newly called workflow is checked too."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
# Each setup action that caches by default, and the input that turns it off when false.
CACHE_OFF = {
    "astral-sh/setup-uv": "enable-cache",
    "actions/setup-node": "package-manager-cache",
}


def _release_workflows() -> dict[str, dict[str, Any]]:
    """The jobs of release.yml and of each local workflow it calls, directly or through another."""
    todo = [".github/workflows/release.yml"]
    workflows: dict[str, dict[str, Any]] = {}
    while todo:
        path = todo.pop()
        if path in workflows:
            continue
        jobs = workflows[path] = yaml.safe_load((ROOT / path).read_text())["jobs"]
        todo += [
            job["uses"].removeprefix("./")
            for job in jobs.values()
            if job.get("uses", "").startswith("./")
        ]
    return workflows


def _setup_steps() -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, jobs in _release_workflows().items():
        for name, job in jobs.items():
            for step in job.get("steps", []):
                if step.get("uses", "").partition("@")[0] in CACHE_OFF:
                    yield path, name, step


def test_the_release_path_includes_the_workflows_release_calls() -> None:
    assert {
        ".github/workflows/release.yml",
        ".github/workflows/lite.yml",
        ".github/workflows/release-check.yml",
    } <= set(_release_workflows())


def test_every_release_setup_step_turns_its_package_cache_off() -> None:
    found: set[str] = set()
    cached: list[str] = []
    for path, job, step in _setup_steps():
        action = step["uses"].partition("@")[0]
        found.add(action)
        key = CACHE_OFF[action]
        if (step.get("with") or {}).get(key) is not False:
            cached.append(f"{path} job {job}: {action} without `{key}: false`")
    # An action renamed in the workflows would otherwise leave nothing to check.
    assert found == set(CACHE_OFF)
    assert not cached

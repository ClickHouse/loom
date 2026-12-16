"""The timeline benchmark's task list is the one its pre-registration states."""

import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parents[2] / "bench" / "issue_fix_timeline"
TASKS = json.loads((HERE / "tasks.json").read_text())
TEXT = " ".join((HERE / "preregistration.txt").read_text().split())  # line breaks are layout


def test_counts_are_the_stated_ones() -> None:
    by_repo = Counter(t["repository"] for t in TASKS)
    assert len(TASKS) == len({t["id"] for t in TASKS}) == 153
    for repo, n in by_repo.items():
        assert f"{repo} {n}" in TEXT
    assert sum(t["graded"] for t in TASKS) == 149 and "Graded: 149" in TEXT
    assert sum(t["multi_file"] for t in TASKS) == 90 and "the 90 multi_file tasks" in TEXT
    assert sum(t["long"] for t in TASKS) == 23 and "the 23 long tasks" in TEXT
    assert all(t["id"] in TEXT for t in TASKS if not t["graded"])


def test_each_repository_is_one_unbroken_order() -> None:
    for repo in {t["repository"] for t in TASKS}:
        positions = [t["position"] for t in TASKS if t["repository"] == repo]
        assert positions == list(range(1, len(positions) + 1))
        assert all(
            t["id"].rsplit("-", 1)[0].replace("__", "/") == repo
            for t in TASKS
            if t["repository"] == repo
        )
    assert max(t["position"] for t in TASKS) == 30 and "30 steps, 8 tasks in the first" in TEXT

#!/usr/bin/env python3
"""Prints the long tasks one by one from a rows file: a session's dollars and seconds, by arm.

    python3 bench/issue_fix_long/by_task.py bench/results/issue_fix_long_sessions.tsv
    python3 bench/issue_fix_long/by_task.py bench/results/issue_fix_timeline_sessions.tsv

The tasks are the 23 of tasks.json beside this file, each linked to its bug report. A repetition
of a task counts when both arms hold a session of it that is valid and not set aside (a rows file
without those columns holds counted sessions only). Dollars and seconds are means over the task's
counted repetitions; with one to five repetitions a task they are noisy, and the benchmark's own
reader gives the totals' intervals.
"""

import csv
import json
import sys
from pathlib import Path
from typing import Any

Task = dict[str, Any]  # a task of tasks.json
Pair = tuple[dict[str, str], dict[str, str]]  # a repetition's sessions: without Loom, with Loom


def line(name: str, pairs: list[Pair]) -> str:
    cells = [name, str(len(pairs))]
    for column, digits in (("dollars", 3), ("wall_seconds", 0)):
        without, loom = (sum(float(p[arm][column]) for p in pairs) / len(pairs) for arm in (0, 1))
        cells.append(f"{without:.{digits}f} → {loom:.{digits}f}")
        cells.append(f"{100 * (loom / without - 1):+.0f}%".replace("-", "−"))
    return "| " + " | ".join(cells) + " |"


def repetitions(rows_file: str) -> list[tuple[Task, list[Pair]]]:
    """Each task of tasks.json that the rows hold, with its counted repetitions."""
    tasks = json.loads(Path(__file__).with_name("tasks.json").read_text(encoding="utf-8"))
    with open(rows_file, encoding="utf-8", newline="") as f:
        rows = [
            r
            for r in csv.DictReader(f, delimiter="\t")
            if r.get("state", "valid") == "valid" and not r.get("set_aside")
        ]
    by_arm = {(r["task"], r["repetition"], r["arm"]): r for r in rows}
    out = []
    for t in tasks:
        reps = sorted({k[1] for k in by_arm if k[0] == t["id"]})
        counted = [
            (by_arm[t["id"], rep, "N"], by_arm[t["id"], rep, "L"])
            for rep in reps
            if (t["id"], rep, "N") in by_arm and (t["id"], rep, "L") in by_arm
        ]
        if counted:
            out.append((t, counted))
    return out


def report(task: Task) -> str:
    """The bug report a task's id names: an issue of its repository, or a pull request."""
    number = task["id"].rsplit("-", 1)[1]  # an issue's number; "pr" before a pull request's
    kind = f"pull/{number[2:]}" if number.startswith("pr") else f"issues/{number}"
    return f"https://github.com/{task['repository']}/{kind}"


def table(rows_file: str) -> list[str]:
    by_task = repetitions(rows_file)
    out = [line(f"[`{t['id']}`]({report(t)})", pairs) for t, pairs in by_task]
    return [*out, line("All long tasks", [p for _, pairs in by_task for p in pairs])]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print("\n".join(table(sys.argv[1])))

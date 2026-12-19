#!/usr/bin/env python3
"""Prints the long tasks one by one from a rows file: resolved sessions, dollars and seconds.

    python3 by_task.py bench/results/issue_fix_long_sessions.tsv
    python3 by_task.py bench/results/issue_fix_timeline_sessions.tsv

The tasks are the 23 of tasks.json beside this file. A repetition of a task counts when both arms
hold a session of it that is valid and not set aside (a rows file without those columns holds
counted sessions only). Dollars and seconds are means over the task's counted repetitions; with two
to five repetitions a task they are noisy, and the benchmark's own reader gives the intervals.
"""

import csv
import json
import sys
from pathlib import Path


def table(rows_file: str) -> list[str]:
    tasks = json.loads(Path(__file__).with_name("tasks.json").read_text(encoding="utf-8"))
    with open(rows_file, encoding="utf-8", newline="") as f:
        rows = [
            r
            for r in csv.DictReader(f, delimiter="\t")
            if r.get("state", "valid") == "valid" and not r.get("set_aside")
        ]
    by_arm = {(r["task"], r["repetition"], r["arm"]): r for r in rows}

    def line(name: str, pairs: list[tuple[dict[str, str], dict[str, str]]]) -> str:
        def mean(arm: int, column: str) -> float:
            return sum(float(p[arm][column]) for p in pairs) / len(pairs)

        def cell(column: str, digits: int) -> str:
            none, loom = mean(0, column), mean(1, column)
            change = f"{100 * (loom / none - 1):+.0f}%".replace("-", "−")
            return f"{none:.{digits}f} → {loom:.{digits}f} | {change}"

        graded = [p for p in pairs if p[0]["graded"] == "yes"]
        solved = [sum(p[arm]["resolved"] == "yes" for p in graded) for arm in (0, 1)]
        quality = f"{solved[0]} → {solved[1]} of {len(graded)}" if graded else "not graded"
        cells = (name, str(len(pairs)), quality, cell("dollars", 3), cell("wall_seconds", 0))
        return "| " + " | ".join(cells) + " |"

    out, every = [], []
    for t in tasks:
        reps = sorted({k[1] for k in by_arm if k[0] == t["id"]})
        pairs = [
            (by_arm[t["id"], rep, "N"], by_arm[t["id"], rep, "L"])
            for rep in reps
            if (t["id"], rep, "N") in by_arm and (t["id"], rep, "L") in by_arm
        ]
        if pairs:
            out.append(line(f"`{t['id']}`", pairs))
            every += pairs
    return [*out, line("All long tasks", every)]


if __name__ == "__main__":
    print("\n".join(table(sys.argv[1])) if len(sys.argv) == 2 else __doc__)

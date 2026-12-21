"""The Tasks panel has words for every key of a reminder's `waiting` map the server
words: `WAITING_LABEL` in frontend/src/lib/tasks.ts labels the counted keys in the order
the objective lists them, each followed by the days its oldest has waited, and
`WAITING_FLAG` says the flags. A key with neither is drawn by its name."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain import reminders as rules

TASKS = Path(__file__).resolve().parents[2] / "frontend/src/lib/tasks.ts"


def _keys(name: str) -> list[str]:
    source = TASKS.read_text(encoding="utf-8")
    m = re.search(rf"export const {name}: Record<string, string> = \{{(.*?)\n\}};", source, re.S)
    assert m, f"{name} not found in frontend/src/lib/tasks.ts"
    return re.findall(r"^\s+(\w+):", m.group(1), re.M)


def test_the_panel_labels_the_counted_keys_in_the_objectives_order() -> None:
    counted = [
        k
        for key in rules.WAITING_WORDS
        for k in (key, *([rules.OLDEST[key]] if key in rules.OLDEST else []))
    ]
    assert _keys("WAITING_LABEL") == counted


def test_the_panel_says_the_flags() -> None:
    assert _keys("WAITING_FLAG") == list(rules.WAITING_FLAGS)

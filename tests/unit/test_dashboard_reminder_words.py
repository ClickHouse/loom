"""The Tasks panel has words for every key of a reminder's `waiting` map the server
words. `WAITING_LABEL` in frontend/src/lib/tasks.ts labels the counted keys in the order
the objective lists them, a key that has one followed by the days its oldest has waited;
`WAITING_FLAG` says the flags; the two sources keys are one sentence of their own. A key
with none of these is drawn by its name."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain import reminders as rules

TASKS = Path(__file__).resolve().parents[2] / "frontend/src/lib/tasks.ts"


def _keys(name: str) -> list[str]:
    source = TASKS.read_text(encoding="utf-8")
    m = re.search(rf"export const {name}: Record<string, string> = \{{(.*?)\n\}};", source, re.S)
    assert m, f"{name} not found in {TASKS.name}"
    return re.findall(r"^\s+(\w+):", m.group(1), re.M)


def _same(name: str, served: list[str]) -> None:
    keys = _keys(name)
    missing, extra = sorted(set(served) - set(keys)), sorted(set(keys) - set(served))
    assert not missing and not extra, (
        f"edit {name} in {TASKS.name}: missing {missing}, extra {extra}"
    )
    assert keys == served, f"order {name} in {TASKS.name} as the server's sentence lists them"


def test_the_panel_labels_the_counted_keys_in_the_objectives_order() -> None:
    _same(
        "WAITING_LABEL",
        [k for key in rules.WAITING_WORDS for k in (key, rules.OLDEST.get(key)) if k],
    )


def test_the_panel_says_the_flags() -> None:
    _same("WAITING_FLAG", list(rules.WAITING_FLAGS))


def test_the_panel_reads_the_two_sources_keys() -> None:
    source = TASKS.read_text(encoding="utf-8")
    for key in (rules.SOURCES_WITHHELD, rules.SOURCES_DELETE_AT):
        assert f'"{key}"' in source, f"{TASKS.name} reads no {key}: the panel would draw it by name"

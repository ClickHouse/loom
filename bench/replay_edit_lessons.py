"""Check automatic edit lessons against the history available at the read.

Run `PYTHONPATH=$PWD .venv/bin/python bench/replay_edit_lessons.py pairs.json`.
The input is one Study of paired edits. Use opaque identifiers throughout. Keep the
same task, model, instructions, source and grader in both arms. Bind their digest in
`conditions`, separately from the digest of the advertised tools and permissions.

For each task, supply the authorized history of the target's candidates, including
changes of eligibility. Each observation replaces the previous state of that logical
row. Keep the original observation time, in microseconds on the same clock as the
read, and the guidance recorded then. Never rebuild that history from a final snapshot.
Use distinct receipt IDs for the exact revisions, and label the relevant ones before
reading grades. The capture must include removals with no link or guidance.

The replay checks eligibility. Ranking and budget fit remain outside this check.
Only a client receipt proves delivery before the edit. The paired verifier supplies grades.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt

from bench.code_graph import Name, Stamp
from server.code.app.symbol.edit_lessons import _current
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.use_guidance import CodeState, UseGuidance


class Target(Stamp, frozen=True):
    path: Name
    symbol: Name


class Observation(BaseModel, strict=True, extra="forbid"):
    # Bind row to the full memory identity. The receipt names its version.
    row: Name
    receipt: Name
    observed_us: PositiveInt
    target: Target | None
    definition: bool
    code_state: CodeState
    changed_dependencies: NonNegativeInt
    guidance: UseGuidance | None

    def applies(self, target: Target) -> bool:
        if self.target != target or self.guidance is None:
            return False
        # The definition prefix carries policy. No text or actual key is needed.
        note = {
            "memory_key": DEFINITION_KEY_PREFIX if self.definition else "",
            "code_state": self.code_state,
            "dependencies_changed_more": self.changed_dependencies,
            "use_guidance": self.guidance.model_dump(),
        }
        return bool(_current([note]))


class Delivery(BaseModel, strict=True, extra="forbid"):
    received_us: PositiveInt
    receipts: list[Name]


class Arm(BaseModel, strict=True, extra="forbid"):
    target: Target
    conditions: Name
    tools: Name
    correct: bool | None
    first_edit_us: PositiveInt
    # One automatic reply. An empty list confirms no lessons. None means unknown.
    delivery: Delivery | None


class Pair(BaseModel, strict=True, extra="forbid"):
    task: Name
    read_us: PositiveInt
    history: list[Observation]
    relevant: list[Name]
    baseline: Arm
    recall: Arm

    def eligible(self) -> set[str] | None:
        latest: dict[str, Observation] = {}
        seen: set[tuple[str, int]] = set()
        owners: dict[str, str] = {}
        for item in self.history:
            if item.observed_us > self.read_us:
                continue
            if owners.setdefault(item.receipt, item.row) != item.row:
                raise ValueError("one receipt cannot name two memories")
            when = (item.row, item.observed_us)
            if item.observed_us == self.read_us or when in seen:
                return None  # the clock cannot order these observations
            seen.add(when)
            if item.row not in latest or item.observed_us > latest[item.row].observed_us:
                latest[item.row] = item
        return {r.receipt for r in latest.values() if r.applies(self.recall.target)}

    def exclusion(self) -> str:
        a, b = self.baseline, self.recall
        if a.target != b.target or a.conditions != b.conditions:
            return "conditions_changed"
        if a.tools != b.tools:
            return "tool_access_changed"
        if a.delivery is None or b.delivery is None:
            return "delivery_unknown"
        if a.delivery.received_us >= a.first_edit_us or not (
            self.read_us < b.delivery.received_us < b.first_edit_us
        ):
            return "delivery_unordered"
        if a.delivery.receipts:
            return "baseline_received_lessons"
        if a.correct is None or b.correct is None:
            return "ungraded"
        return ""


class Study(BaseModel, strict=True, extra="forbid"):
    source: Literal["fixture", "recorded"]
    pairs: list[Pair] = Field(min_length=1)


def report(study: Study) -> dict[str, Any]:
    """Count grade transitions even when the replay would have withheld the lesson."""
    tasks: set[str] = set()
    exclusions: Counter[str] = Counter()
    transitions = dict(correct_then_wrong=0, wrong_then_correct=0, both_correct=0, both_wrong=0)
    delivered = transitions.copy()
    history_unknown = relevant = missed = ineligible = unrelated = 0
    eligible_relevant = eligible_irrelevant = 0
    for pair in study.pairs:
        if pair.task in tasks:
            raise ValueError("duplicate task")
        tasks.add(pair.task)
        if reason := pair.exclusion():
            exclusions[reason] += 1
            continue
        a, b = pair.baseline.correct, pair.recall.correct
        if a == b:
            outcome = "both_correct" if a else "both_wrong"
        else:
            outcome = "correct_then_wrong" if a else "wrong_then_correct"
        transitions[outcome] += 1
        assert pair.recall.delivery is not None  # checked in exclusion
        received = set(pair.recall.delivery.receipts)
        if received:
            delivered[outcome] += 1
        eligible = pair.eligible()
        if eligible is None:
            history_unknown += 1
            continue
        wanted = set(pair.relevant)
        eligible_relevant += len(eligible & wanted)
        eligible_irrelevant += len(eligible - wanted)
        relevant += len(wanted)
        missed += len(wanted - received)
        ineligible += len(received - eligible)
        unrelated += len(received - wanted)
    return {
        "source": study.source,
        "tasks": len(tasks),
        "excluded": dict(exclusions),
        "paired": transitions,
        "with_delivery": delivered,
        "history_unknown": history_unknown,
        "relevant": relevant,
        "eligible_relevant": eligible_relevant,
        "eligible_irrelevant": eligible_irrelevant,
        "missed": missed,
        "ineligible_delivered": ineligible,
        "irrelevant_delivered": unrelated,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    args = parser.parse_args()
    print(json.dumps(report(Study.model_validate_json(args.study.read_bytes())), indent=2))


if __name__ == "__main__":
    main()

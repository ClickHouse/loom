"""A `decision.record` input for the decision tests, with every field filled."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_decision import DecisionRecordInput
from server.memory.domain.decision_people import People, PersonRef, to_record


def record_input(**over: Any) -> DecisionRecordInput:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="claude",
        run_id="r1",
        category="Deploy",
        scenario="Roll back or hotfix the 26.5 image?",
        reasoning="Rollback is 2 minutes; the fix is untested.",
        outcome="rollback",
        alternatives=["hotfix forward", "wait"],
        confidence=0.8,
        caused_by=["ci:flaky-runner"],
        influenced_by=["policy:no-friday-deploys", ""],
    )
    base.update(over)
    return DecisionRecordInput(**base)


def person_ref(name: str) -> str:
    """The ref the people writer stores for a person named `name` with one person key."""
    return str(to_record(People(owner=PersonRef(name, ("pk-1",))))["owner_ref"])

"""Scripted verifier grades check the scorer without making claims about solver quality."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from bench.replay_edit_lessons import Pair, Study, report
from server.memory.domain.use_guidance import guidance_for_row

TARGET = dict(scope="reader", repo="repo", revision="head", path="cart.py", symbol="Cart.pay")


def observation(at: int, *, status: str = "active", **changes: Any) -> dict[str, Any]:
    row = dict(
        status=status,
        requires_review=False,
        source_class="asserted",
        content_sha256="a" * 64,
        verified_sha256="a" * 64,
        verified_by="human:reviewer",
    )
    guidance = guidance_for_row(row, code_state="fresh", source_state="not_applicable")
    return (
        dict(
            row="lesson",
            receipt=f"revision-{at}",
            observed_us=at,
            target=TARGET,
            definition=False,
            code_state="fresh",
            changed_dependencies=0,
            guidance=guidance.model_dump(),
        )
        | changes
    )


def pair(
    task: str,
    history: list[dict[str, Any]],
    *,
    relevant: bool = False,
    received: bool = False,
    before: bool = True,
    after: bool = True,
) -> dict[str, Any]:
    arm = dict(target=TARGET, conditions="same", tools="fixed", first_edit_us=50)
    delivery = dict(received_us=40, receipts=[])
    return dict(
        task=task,
        read_us=30,
        history=history,
        relevant=["revision-10"] if relevant else [],
        baseline=arm | dict(correct=before, delivery=delivery),
        recall=arm
        | dict(
            correct=after, delivery=delivery | dict(receipts=["revision-10"] if received else [])
        ),
    )


def fixture() -> Study:
    old = observation(10)
    cases = [
        pair("empty", []),
        pair("irrelevant", [observation(10, target=TARGET | dict(symbol="Cart.show"))]),
        pair("superseded", [observation(20, status="superseded"), old]),
        pair("contradicted", [old, observation(20, status="conflicted")]),
        pair(
            "helpful",
            [old, observation(60, status="conflicted")],
            relevant=True,
            received=True,
            before=False,
        ),
        pair("harmful", [old], relevant=True, received=True, after=False),
        pair(
            "obsolete delivery",
            [old, observation(20, status="superseded")],
            received=True,
            after=False,
        ),
    ]
    return Study.model_validate_json(json.dumps(dict(source="fixture", pairs=cases)))


def test_history_and_grades_are_independent() -> None:
    study = fixture()
    for case in study.pairs:
        assert case.eligible() == set(case.relevant), case.task
    assert report(study) == {
        "source": "fixture",
        "tasks": 7,
        "excluded": {},
        "paired": dict(correct_then_wrong=2, wrong_then_correct=1, both_correct=4, both_wrong=0),
        "with_delivery": dict(
            correct_then_wrong=2, wrong_then_correct=1, both_correct=0, both_wrong=0
        ),
        "history_unknown": 0,
        "relevant": 2,
        "eligible_relevant": 2,
        "eligible_irrelevant": 0,
        "missed": 0,
        "ineligible_delivered": 1,
        "irrelevant_delivered": 1,
    }


@pytest.mark.parametrize("field", [*TARGET])
def test_exact_subject_and_revision_required(field: str) -> None:
    wrong = observation(10, target=TARGET | {field: "other"})
    assert Pair.model_validate(pair("case", [wrong])).eligible() == set()


@pytest.mark.parametrize(
    "change",
    [dict(guidance=None), dict(changed_dependencies=1), dict(target=None), dict(definition=True)],
)
def test_loss_of_evidence_blocks_an_earlier_revision(change: dict[str, Any]) -> None:
    history = [observation(10), observation(20, **change)]
    assert Pair.model_validate(pair("case", history)).eligible() == set()


@pytest.mark.parametrize("at", [10, 30])
def test_unordered_history_cannot_hide_a_graded_regression(at: int) -> None:
    history = [observation(10), observation(at, status="conflicted")]
    case = Pair.model_validate(pair("case", history, received=True, after=False))
    result = report(Study(source="fixture", pairs=[case]))
    assert result["history_unknown"] == 1
    assert result["paired"]["correct_then_wrong"] == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (dict(tools="different"), "tool_access_changed"),
        (dict(conditions="different"), "conditions_changed"),
        (dict(correct=None), "ungraded"),
        (dict(delivery=None), "delivery_unknown"),
        (dict(first_edit_us=40), "delivery_unordered"),
        (dict(delivery=dict(received_us=30, receipts=[])), "delivery_unordered"),
    ],
)
def test_unmatched_arms_are_counted_apart(change: dict[str, Any], reason: str) -> None:
    case = pair("case", [observation(10)], received=True, after=False)
    case["recall"].update(change)
    result = report(Study.model_validate(dict(source="fixture", pairs=[case])))
    assert result["excluded"] == {reason: 1}
    assert not any(result["paired"].values())


def test_unobserved_and_missing_lessons() -> None:
    missing = pair("miss", [observation(10)], relevant=True, after=False)
    future = pair("future", [observation(50)], received=False)
    study = Study.model_validate(dict(source="fixture", pairs=[missing, future]))
    assert study.pairs[1].eligible() == set()
    result = report(study)
    assert result["missed"] == result["paired"]["correct_then_wrong"] == 1
    assert not any(result["with_delivery"].values())


def test_no_implicit_grades_or_double_counting() -> None:
    case = pair("case", [])
    with pytest.raises(ValueError, match="duplicate task"):
        report(Study.model_validate(dict(source="fixture", pairs=[case, case])))
    case["baseline"]["correct"] = "yes"
    with pytest.raises(ValidationError):
        Pair.model_validate(case)


def test_baseline_delivery_makes_a_pair_incomparable() -> None:
    case = pair("case", [observation(10)], received=True)
    case["baseline"]["delivery"]["receipts"] = ["revision-10"]
    assert Pair.model_validate(case).exclusion() == "baseline_received_lessons"


def test_receipt_requires_one_row_and_is_counted_once() -> None:
    history = [observation(10), observation(15, row="other", receipt="revision-10")]
    with pytest.raises(ValueError, match="two memories"):
        Pair.model_validate(pair("ambiguous", history)).eligible()
    case = pair("unexpected", [observation(10)], received=True)
    case["recall"]["delivery"]["receipts"].append("revision-10")
    result = report(Study.model_validate(dict(source="fixture", pairs=[case])))
    assert result["eligible_irrelevant"] == result["irrelevant_delivered"] == 1

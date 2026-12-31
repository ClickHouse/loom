"""The evidence conditions of a copy rule: their bounds, the floor a stated reliance
rate stands on, and their stored form.

What this file holds is that a body stating them is refused when it breaks their
rules, that they never make a rule by themselves, and that the text a rule stores
names them exactly, so a build that does not know them reads the rule as unreadable.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.domain.copy_rules import (
    MAX_EVIDENCE_DAYS,
    MAX_EVIDENCE_RUNS,
    CopyRuleConditions,
    Evidence,
    canonical,
    matches,
    stored_conditions,
    unevaluated,
)

NOW = datetime(2030, 1, 31, 12, 0, 0)
_EVIDENCE = {"min_reused_runs": 5, "within_days": 30}


def _evidence(**over: Any) -> dict[str, Any]:
    return {**_EVIDENCE, **over}


def _rule(**conditions: Any) -> CopyRuleConditions:
    return CopyRuleConditions.model_validate({"pinned": True, **conditions})


@pytest.mark.parametrize(
    "evidence",
    [
        {"within_days": 30},
        {"min_reused_runs": 5},
        _evidence(min_reused_runs=0),
        _evidence(min_reused_runs=101),
        _evidence(within_days=0),
        _evidence(within_days=91),
        _evidence(min_positive_reliance_rate=0.49),
        _evidence(min_positive_reliance_rate=1.01),
        _evidence(max_harm_runs=-1),
        _evidence(reader_count=5),
    ],
)
def test_evidence_bounds_and_required_numbers(evidence: dict[str, Any]) -> None:
    """Both counts are required and bounded, the rate sits between 0.5 and 1.0, the
    harm bound is not negative, and an unknown key inside `evidence` is refused, as
    one beside it is."""
    assert (MAX_EVIDENCE_RUNS, MAX_EVIDENCE_DAYS) == (100, 90)
    for kept in (
        {"min_reused_runs": 1, "within_days": 1},
        {"min_reused_runs": 100, "within_days": 90},
        _evidence(min_positive_reliance_rate=0.5),
        _evidence(min_positive_reliance_rate=1.0),
        _evidence(max_harm_runs=3),
    ):
        assert Evidence.model_validate(kept)
    with pytest.raises(ValidationError):
        Evidence.model_validate(evidence)


def test_a_rate_stands_on_a_floor_of_two_runs() -> None:
    """Fails when a stated rate is taken over a total of one: one positive run of one
    run would meet any rate, so the floor the rate is taken over is held at 2 or more.
    A rule that states no rate may ask for a single run."""
    with pytest.raises(ValidationError, match="min_reused_runs of 2 or more"):
        Evidence.model_validate(_evidence(min_reused_runs=1, min_positive_reliance_rate=1.0))
    assert Evidence.model_validate(_evidence(min_reused_runs=2, min_positive_reliance_rate=1.0))
    assert Evidence.model_validate(_evidence(min_reused_runs=1))


@pytest.mark.parametrize(
    "conditions",
    [
        {"evidence": _EVIDENCE},
        {"no_open_problem_reports": True},
        {"max_sensitivity": "low"},
        {"evidence": _EVIDENCE, "agent": "writer"},
        {"max_sensitivity": "normal", "updated_within_days": 7},
    ],
)
def test_the_new_conditions_only_narrow(conditions: dict[str, Any]) -> None:
    """Fails when a new condition counts as a selecting one: a rule holding only it
    would select every memory of the source that meets it."""
    with pytest.raises(ValidationError, match="conditions need one of"):
        CopyRuleConditions.model_validate(conditions)
    assert CopyRuleConditions.model_validate({"pinned": True, **conditions})


def test_the_new_conditions_take_only_their_stated_values() -> None:
    """`no_open_problem_reports` is true or absent, and `max_sensitivity` names one of
    its two ceilings; anything else is refused rather than read as no condition."""
    for conditions in (
        {"no_open_problem_reports": False},
        {"max_sensitivity": "high"},
        {"max_sensitivity": True},
    ):
        with pytest.raises(ValidationError):
            _rule(**conditions)


def test_canonical_names_the_new_conditions() -> None:
    """The stored text of a rule that states the new conditions names them in key
    order, a rate left unstated is left out, and the harm bound a body leaves to its
    default stores as one that states it, so the two bodies store the same text."""
    plain = CopyRuleConditions.model_validate({"tags_all": ["b", "a"], "pinned": True})
    assert canonical(plain) == '{"pinned":true,"tags_all":["a","b"]}'
    stated = _rule(
        evidence=_evidence(min_positive_reliance_rate=0.8),
        no_open_problem_reports=True,
        max_sensitivity="low",
    )
    text = canonical(stated)
    assert text == (
        '{"evidence":{"max_harm_runs":0,"min_positive_reliance_rate":0.8,'
        '"min_reused_runs":5,"within_days":30},"max_sensitivity":"low",'
        '"no_open_problem_reports":true,"pinned":true}'
    )
    assert stored_conditions(text) == (
        {
            "evidence": {
                "max_harm_runs": 0,
                "min_positive_reliance_rate": 0.8,
                "min_reused_runs": 5,
                "within_days": 30,
            },
            "max_sensitivity": "low",
            "no_open_problem_reports": True,
            "pinned": True,
        },
        True,
    )
    implicit = _rule(evidence=_EVIDENCE)
    explicit = _rule(evidence=_evidence(max_harm_runs=0))
    assert canonical(implicit) == canonical(explicit)
    assert canonical(implicit) == (
        '{"evidence":{"max_harm_runs":0,"min_reused_runs":5,"within_days":30},"pinned":true}'
    )


def test_stored_conditions_fail_closed_on_the_new_conditions() -> None:
    """A stored body is unreadable when its evidence breaks the bounds, when a key
    inside `evidence` is one this build does not know, and when a condition beside
    them is unknown: each reads as a rule this build cannot evaluate, never as the
    conditions that remain."""
    for text in (
        '{"evidence":{"min_reused_runs":0,"within_days":30},"pinned":true}',
        '{"evidence":{"min_reused_runs":1,"min_positive_reliance_rate":1.0,'
        '"within_days":30},"pinned":true}',
        '{"evidence":{"min_reused_runs":5,"reader_count":5,"within_days":30},"pinned":true}',
        '{"max_sensitivity":"high","pinned":true}',
        '{"pinned":true,"relied_on":true}',
        "not json",
    ):
        _, readable = stored_conditions(text)
        assert readable is False, text


def test_the_harm_bound_is_not_taken_from_the_window() -> None:
    """`within_days` bounds the reliance counts and nothing else: a body may state a
    harm bound of 0 with the shortest window, and the stored text keeps the two
    numbers apart, so harm over all time is never read as harm inside the window."""
    evidence = Evidence.model_validate({"min_reused_runs": 1, "within_days": 1, "max_harm_runs": 0})
    assert evidence.max_harm_runs == 0
    assert evidence.within_days == 1


def test_unevaluated_names_the_conditions_this_build_does_not_apply() -> None:
    """The conditions a rule states that no candidate query and no row check applies
    are named, in declaration order, so an evaluation can refuse the rule for them;
    a rule that states none of them names none."""
    assert unevaluated(_rule()) == ()
    assert unevaluated(_rule(evidence=_EVIDENCE)) == ("evidence",)
    assert unevaluated(
        _rule(
            evidence=_EVIDENCE,
            no_open_problem_reports=True,
            max_sensitivity="low",
        )
    ) == ("evidence", "no_open_problem_reports", "max_sensitivity")
    assert unevaluated(_rule(served_to={"readers": 2, "within_days": 30})) == ()


def test_the_python_form_ignores_the_new_conditions() -> None:
    """`matches` judges a row by its own columns: it answers the same with and without
    the new conditions, as it does for `served_to`, since none of them is a column of
    the row."""
    row = SimpleNamespace(
        tags=[],
        memory_key="runbook/deploy",
        memory_type="semantic",
        pinned=1,
        verified_by="",
        verified_sha256="",
        content_sha256="a" * 64,
        actor="human:alice",
        updated_at=NOW,
    )
    without = CopyRuleConditions.model_validate({"key_prefix": "runbook/"})
    with_them = CopyRuleConditions.model_validate(
        {
            "key_prefix": "runbook/",
            "evidence": _EVIDENCE,
            "no_open_problem_reports": True,
            "max_sensitivity": "low",
        }
    )
    assert matches(without, row, NOW) is True
    assert matches(with_them, row, NOW) == matches(without, row, NOW)

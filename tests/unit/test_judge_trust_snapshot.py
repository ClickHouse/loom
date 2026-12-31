"""server/observability/judge_trust.py: a trust snapshot round-trips, refuses what it cannot
read by name, and passes or fails its thresholds for stated reasons."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.observability.judge_trust import (
    SNAPSHOT_MAX_CHARS,
    SNAPSHOT_VERSION,
    TrustSnapshot,
    TrustThresholds,
    parse_snapshot,
    parse_thresholds,
    passes,
    snapshot_json,
    thresholds_from,
)

FP = "jf1:" + "0123456789abcdef" * 2
SNAPSHOT = TrustSnapshot(
    fingerprint=FP,
    labels=140,
    labels_by_cohort=(("cohort-a", 80), ("cohort-b", 60)),
    agreement=0.93,
    agreement_lower=0.8734,
    wrong_recall=0.9,
    wrong_recall_lower=0.79,
    undecided_rate=0.02,
    self_agreement=0.95,
    youden_j=0.9,
    tpr=0.93,
    fpr=0.03,
    n_pos=90,
    n_neg=50,
    cost_ratio=0.5,
    judge_usd_per_item=0.002,
    alpha=None,
    coverage=1.0,
    coverage_by_tier=(),
    grounding_agreement=None,
    grounding_human_agreement=None,
    broken=1,
    created_at="2026-03-14T00:00:00Z",
)


def _stored(**changes: Any) -> dict[str, Any]:
    return {**json.loads(snapshot_json(SNAPSHOT)), **changes}


def test_the_stored_fields_are_these() -> None:
    # A field added to the snapshot is a format change: the version and every reader move.
    assert list(_stored()) == sorted(
        [
            "version",
            "fingerprint",
            "labels",
            "labels_by_cohort",
            "agreement",
            "agreement_lower",
            "wrong_recall",
            "wrong_recall_lower",
            "undecided_rate",
            "self_agreement",
            "youden_j",
            "tpr",
            "fpr",
            "n_pos",
            "n_neg",
            "cost_ratio",
            "judge_usd_per_item",
            "alpha",
            "coverage",
            "coverage_by_tier",
            "grounding_agreement",
            "grounding_human_agreement",
            "broken",
            "created_at",
        ]
    )
    assert _stored()["version"] == SNAPSHOT_VERSION


def test_a_snapshot_round_trips() -> None:
    assert parse_snapshot(snapshot_json(SNAPSHOT)) == SNAPSHOT
    tiered = dataclasses.replace(
        SNAPSHOT,
        alpha=0.05,
        coverage=0.9,
        coverage_by_tier=(("checker", 0.6), ("verifier", 0.3), ("undecided", 0.1)),
        grounding_agreement=0.97,
        grounding_human_agreement=0.95,
    )
    assert parse_snapshot(snapshot_json(tiered)) == tiered
    text = snapshot_json(SNAPSHOT)
    assert text.endswith("}\n") and snapshot_json(parse_snapshot(text)) == text


@pytest.mark.parametrize(
    ("stored", "message"),
    [
        ({"version": 2}, "trust snapshot version 2; this build reads 1"),
        ({"version": True}, "trust snapshot version True; this build reads 1"),
        ({"version": 1.0}, "trust snapshot version 1.0; this build reads 1"),
        ({"version": "1"}, "trust snapshot version '1'; this build reads 1"),
        ({"labels": -1}, "trust snapshot labels: -1 is not a count"),
        ({"labels": 1.5}, "trust snapshot labels: 1.5 is not a count"),
        ({"labels": True}, "trust snapshot labels: True is not a count"),
        ({"agreement": 1.2}, "trust snapshot agreement: 1.2 is outside [0, 1]"),
        ({"agreement": "high"}, "trust snapshot agreement: 'high' is not a number"),
        ({"agreement": True}, "trust snapshot agreement: True is not a number"),
        ({"youden_j": -1.5}, "trust snapshot youden_j: -1.5 is outside [-1, 1]"),
        ({"cost_ratio": -0.1}, "trust snapshot cost_ratio: -0.1 is outside [0, inf)"),
        ({"alpha": 2}, "trust snapshot alpha: 2 is outside [0, 1]"),
        ({"fingerprint": "jf1:XYZ"}, "trust snapshot fingerprint jf1:XYZ: not jf1 and 32"),
        ({"created_at": "2026-03-14"}, "is not an ISO-8601 UTC time ending in Z"),
        ({"created_at": "yesterdayZ"}, "is not an ISO-8601 UTC time ending in Z"),
        ({"created_at": "2026-03-14Z"}, "is not an ISO-8601 UTC time ending in Z"),
        ({"created_at": "2026-03-14T00:00:00+05:00Z"}, "is not an ISO-8601 UTC time ending"),
        ({"labels_by_cohort": {"a": 1}}, "is not a list of [name, figure] pairs"),
        ({"labels_by_cohort": [["a", -2]]}, "trust snapshot labels_by_cohort a: -2 is not a"),
        ({"coverage_by_tier": [["second_opinion", 0.5]]}, "tier second_opinion is not one of"),
        ({"extra": 1}, "trust snapshot has an unknown key extra"),
        # A name listed twice, tiers out of order, and two figures that tell one value
        # but disagree, are refused rather than read one way by one reader.
        (
            {"labels_by_cohort": [["cohort-a", 70], ["cohort-a", 70]]},
            "trust snapshot labels_by_cohort: cohort-a is named twice",
        ),
        (
            {"coverage_by_tier": [["checker", 0.5], ["checker", 0.5]]},
            "trust snapshot coverage_by_tier: checker is named twice",
        ),
        (
            {"coverage_by_tier": [["verifier", 0.3], ["checker", 0.6]]},
            "tiers verifier, checker are not in the order checker, verifier, second_family",
        ),
        ({"youden_j": 0.5}, "trust snapshot youden_j 0.5 is not tpr - fpr (0.9000)"),
        ({"labels": 141}, "trust snapshot labels 141 is not the sum of labels_by_cohort (140)"),
    ],
)
def test_a_bad_figure_is_refused_by_name(stored: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError) as e:
        parse_snapshot(json.dumps(_stored(**stored)))
    assert message in str(e.value)


@pytest.mark.parametrize("key", ["version", "fingerprint", "broken", "created_at", "alpha"])
def test_a_missing_key_is_refused(key: str) -> None:
    stored = _stored()
    del stored[key]
    with pytest.raises(ValueError, match=f"^trust snapshot lacks {key}$"):
        parse_snapshot(json.dumps(stored))


@pytest.mark.parametrize("text", ["", "[]", "1", "not json", "null"])
def test_a_snapshot_that_is_no_json_object_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="^trust snapshot is not a JSON object$"):
        parse_snapshot(text)


def test_the_size_is_checked_first() -> None:
    padded = snapshot_json(SNAPSHOT)[:-2] + " " * SNAPSHOT_MAX_CHARS + "}\n"
    with pytest.raises(ValueError, match=r"characters; at most 16,384$"):
        parse_snapshot(padded)
    many = dataclasses.replace(
        SNAPSHOT, labels_by_cohort=tuple((f"cohort-{n:04d}", 20) for n in range(2000))
    )
    with pytest.raises(ValueError, match="at most 16,384"):
        snapshot_json(many)


def test_the_writer_and_the_reader_measure_one_text() -> None:
    # Every text snapshot_json returns loads, up to the last character it allows.
    def named(n: int) -> TrustSnapshot:
        return dataclasses.replace(SNAPSHOT, labels_by_cohort=(("c" * n, SNAPSHOT.labels),))

    longest = 1 + SNAPSHOT_MAX_CHARS - len(snapshot_json(named(1)))
    text = snapshot_json(named(longest))
    assert len(text) == SNAPSHOT_MAX_CHARS and parse_snapshot(text) == named(longest)
    with pytest.raises(ValueError, match="^trust snapshot is 16,385 characters; at most 16,384$"):
        snapshot_json(named(longest + 1))


def test_j_is_read_to_the_four_places_rates_are_rounded_to() -> None:
    assert parse_snapshot(json.dumps(_stored(youden_j=0.90004))).youden_j == 0.90004
    with pytest.raises(ValueError, match="youden_j 0.9001 is not tpr - fpr"):
        parse_snapshot(json.dumps(_stored(youden_j=0.9001)))


def test_a_snapshot_at_every_threshold_passes() -> None:
    t = TrustThresholds()
    edge = dataclasses.replace(
        SNAPSHOT,
        labels=t.min_labels,
        labels_by_cohort=(("cohort-a", t.min_per_cohort), ("cohort-b", 80)),
        agreement_lower=t.agreement_lower,
        wrong_recall=t.wrong_recall,
        undecided_rate=t.undecided_max,
        self_agreement=t.self_agreement,
        youden_j=t.min_j,
    )
    assert passes(edge) == (True, ())


def test_each_figure_below_its_threshold_is_a_reason_in_a_fixed_order() -> None:
    low = dataclasses.replace(
        SNAPSHOT,
        labels=99,
        labels_by_cohort=(("cohort-a", 19), ("cohort-b", 80)),
        agreement_lower=0.79,
        wrong_recall=0.7,
        undecided_rate=0.14,
        self_agreement=0.85,
        youden_j=0.55,
    )
    assert passes(low) == (
        False,
        (
            "labels 99 < 100",
            "cohort cohort-a: labels 19 < 20",
            "agreement lower bound 0.79 < 0.8",
            "wrong-answer recall 0.7 < 0.8",
            "undecided 14.0% > 10%",
            "self-agreement 0.85 < 0.9",
            "J 0.55 < 0.6",
        ),
    )


def test_the_main_cohorts_are_read_when_named() -> None:
    # A named cohort with no labels fails; a cohort not named is not read.
    t = TrustThresholds(cohorts=("cohort-a", "cohort-c"))
    assert passes(SNAPSHOT, t) == (False, ("cohort cohort-c: labels 0 < 20",))
    thin = dataclasses.replace(SNAPSHOT, labels_by_cohort=(("cohort-a", 130), ("cohort-z", 10)))
    assert passes(thin, TrustThresholds(cohorts=("cohort-a",))) == (True, ())
    assert passes(thin) == (False, ("cohort cohort-z: labels 10 < 20",))


def test_thresholds_read_their_fields_and_refuse_others() -> None:
    assert parse_thresholds("{}") == TrustThresholds()
    stored = json.dumps({"min_labels": 200, "min_j": 0.7, "cohorts": ["cohort-a"]})
    assert parse_thresholds(stored) == TrustThresholds(
        min_labels=200, min_j=0.7, cohorts=("cohort-a",)
    )
    with pytest.raises(ValueError, match="^trust thresholds have an unknown key min_lables$"):
        parse_thresholds('{"min_lables": 5}')
    with pytest.raises(ValueError, match="trust thresholds agreement_lower: 2 is outside"):
        parse_thresholds('{"agreement_lower": 2}')
    with pytest.raises(ValueError, match="trust thresholds cohorts: .* is not a list of names"):
        parse_thresholds('{"cohorts": "cohort-a"}')
    with pytest.raises(ValueError, match="^trust thresholds is not a JSON object$"):
        parse_thresholds("[]")
    # A plan holds its thresholds already parsed; they read the same from the object.
    assert thresholds_from(json.loads(stored)) == parse_thresholds(stored)
    with pytest.raises(ValueError, match="^trust thresholds have an unknown key min_lables$"):
        thresholds_from({"min_lables": 5})

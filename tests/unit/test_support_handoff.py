from __future__ import annotations

import csv

import pytest

from bench.support_handoff import report


def _row(case: str = "one", arm: str = "base", **extra: str) -> dict[str, str]:
    return {
        "client": "test",
        "arm": arm,
        "case": case,
        "prior_type": "absent",
        "lead_seen": "0",
        "pass": "1",
        "source_calls": "4",
        "seconds": "2.5",
        "total": "90",
        **extra,
    }


def test_calls_never_stand_in_for_saved_work() -> None:
    rows = report([_row(), _row(arm="lookup", source_calls="3")])
    assert len(rows) == 4
    assert {r["source_calls"] for r in rows} == {3, 4}
    for entry in rows:
        assert entry["duplicate_optional_checks"] is None
        assert entry["skipped_required_checks"] is None
        assert entry["median_verified_seconds"] is None
        assert entry["usd_per_correct"] is None


def test_all_attempts_cost_money_even_when_one_answer_is_wrong() -> None:
    rows = [
        _row(
            case,
            arm,
            model_usd="0.1",
            verified_seconds=case,
            duplicate_optional_checks="2",
            skipped_required_checks="0",
            **{"pass": str(int(case == "1"))},
        )
        for case in ("1", "2")
        for arm in ("base", "lookup")
    ]
    result = report(rows)[0]
    assert result["correct"] == 1
    assert result["usd_per_correct"] == 0.2
    assert result["median_verified_seconds"] == 1.5
    assert result["duplicate_optional_checks"] == 4
    assert result["skipped_required_checks"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        [_row()],
        [_row(), _row()],
        [_row(), _row(arm="base ")],
        [_row(), _row(arm=" ")],
        [_row(), _row(arm="lookup", prior_type=" all ")],
        [_row(), _row("two", "lookup")],
        [_row(), _row(arm="lookup", prior_type="misleading")],
        [_row(), _row(arm="lookup", seconds="nan")],
    ],
)
def test_refuses_unpaired_or_invalid_rows(rows: list[dict[str, str]]) -> None:
    with pytest.raises(ValueError):
        report(rows)


def test_absent_repeat_and_empty_repeat_are_the_same_pair() -> None:
    rows = csv.DictReader(
        [
            "client,case,arm,prior_type,lead_seen,source_calls,total,seconds,pass,repeat",
            "a,1,base,absent,0,1,2,3,1,",
            "a,1,lookup,absent,0,1,2,3,1,",
            "a,1,base,absent,0,1,2,3,1",
            "a,1,lookup,absent,0,1,2,3,1",
        ]
    )
    with pytest.raises(ValueError, match="Duplicate session"):
        report(rows)


def test_normalizes_all_pair_labels() -> None:
    result = report([_row(), _row(" one ", " lookup ", client=" test", prior_type="absent ")])
    assert {row["arm"] for row in result} == {"base", "lookup"}
    assert len(result) == 4

"""`bench/dependency_marks.py`: which note is written at which commit, the sample drawn from
the marks, and what its labels say."""

from __future__ import annotations

from typing import Any

import pytest

from bench.dependency_marks import by_commit, sample, score


def _mark(n: int, language: str = "python") -> dict[str, Any]:
    return {
        "repository": "https://github.com/acme/widgets.git",
        "agent": "a",
        "memory_key": f"note-{n:03}",
        "path": "src/rules.py",
        "symbol": "src.rules::price_limit",
        "commit": "b" * 40,
        "language": language,
    }


def _labelled(*worth: bool | None, language: str = "python") -> dict[str, Any]:
    marks = [_mark(i, language) | {"worth_a_look": w} for i, w in enumerate(worth)]
    return {"size": len(marks), "marks": marks}


def test_a_seed_draws_the_same_marks_whatever_order_they_come_in() -> None:
    marks = [_mark(n) for n in range(80)]
    drawn = sample(marks, 50, 0)
    assert drawn == sample(marks[::-1], 50, 0)
    assert drawn["marks"] != sample(marks, 50, 1)["marks"]
    assert len({m["memory_key"] for m in drawn["marks"]}) == 50 and drawn["of"] == 80
    assert {m["worth_a_look"] for m in drawn["marks"]} == {None}


def test_fewer_marks_than_the_sample_are_refused() -> None:
    with pytest.raises(SystemExit, match="49 marks"):
        sample([_mark(n) for n in range(49)], 50, 0)


@pytest.mark.parametrize(("worth", "passes"), [(24, False), (25, True)])
def test_half_of_the_sample_worth_a_second_look_passes(worth: int, passes: bool) -> None:
    labelled = _labelled(*(n < worth for n in range(50)))
    labelled["marks"][0]["language"] = "go"
    assert score(labelled) == {
        "marks": 50,
        "worth_a_look": worth,
        "passes": passes,
        "languages": {
            "go": {"marks": 1, "worth_a_look": 1},
            "python": {"marks": 49, "worth_a_look": worth - 1},
        },
    }


def test_a_mark_without_a_label_or_left_out_is_refused() -> None:
    with pytest.raises(SystemExit, match="1 of 2 marks have no label"):
        score(_labelled(True, None))
    with pytest.raises(SystemExit, match="in a sample of 50"):
        score(_labelled(True, True) | {"size": 50})


def test_a_note_is_written_at_the_last_commit_made_by_then() -> None:
    def note(key: str, updated: str | None, **over: Any) -> dict[str, Any]:
        said = {"created_at": "1970-01-01T00:00:05Z", "updated_at": updated}
        return {"memory_key": key, "status": "active", "user_id": "-"} | said | over

    notes = [
        note("older than the history", None),
        note("no time zone", "1970-01-01T00:00:25"),
        note("at a commit", "1970-01-01T00:00:30Z"),
        note("after the last", "1970-01-02T00:00:00+00:00"),
        note("superseded", None, status="superseded"),
        note("one person's", None, user_id="ana"),
    ]
    # the third commit carries an earlier time than the second
    due = by_commit(notes, [10, 20, 15, 30])
    assert [[n["memory_key"] for n in some] for some in due] == [
        ["older than the history"],
        [],
        ["no time zone"],
        ["at a commit", "after the last"],
    ]

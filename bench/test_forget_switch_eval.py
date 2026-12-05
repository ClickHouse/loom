"""Storage-free tests for bench/forget_switch_eval.py's scorer on the generated corpus."""

from __future__ import annotations

from dataclasses import replace

from bench import pi_llm
from bench.forget_switch_eval import CASES, EXISTING, corpus_cases, score


def test_a_corpus_case_scores_the_new_value_and_an_over_retirement() -> None:
    cases = corpus_cases(3)
    assert [c.kind for c in cases] == ["corpus_switch"] * 3
    case = cases[2]
    (stored,) = case.existing
    old, new = pi_llm._val(2, 0), pi_llm._val(2, 1)
    assert old in stored["value"] and new in case.turns[0][1] and old not in case.turns[0][1]
    assert case.may_retire == {stored["memory_key"]} and not case.must_retire

    written = [{"memory_key": "blenthar2_module", "value": f"Blenthar2's module is now {new}."}]
    assert score(case, set(), written) == (True, [])
    # Retiring the stored row is allowed; keeping the old value only is a missing write.
    assert score(case, {stored["memory_key"]}, written) == (True, [])
    ok, why = score(case, set(), [{"memory_key": "k", "value": f"Blenthar2's module is {old}."}])
    assert not ok and why == [f"missing write {new.split('-')}"]

    # The case's own rows decide what an over-retirement is: a key of the
    # hand-written cases' store is not one of them, a second stored row is.
    assert EXISTING[0]["memory_key"] == "user_editor"
    assert score(case, {"user_editor"}, written) == (True, [])
    two_rows = replace(
        case, existing=[stored, {"memory_key": "blenthar2_owner", "value": "Team Ysolde owns it."}]
    )
    assert score(two_rows, {"blenthar2_owner"}, written) == (
        False,
        ["over-retired ['blenthar2_owner']"],
    )


def test_the_hand_written_cases_keep_the_shared_store() -> None:
    assert all(c.existing is EXISTING for c in CASES)
    editor = next(c for c in CASES if c.name == "nl_editor")
    ok, why = score(editor, {"user_city"}, [{"memory_key": "k", "value": "User uses Zed."}])
    assert not ok and why == ["over-retired ['user_city']"]

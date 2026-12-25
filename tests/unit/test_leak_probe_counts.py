"""The leak probe's comparison (`tests/integration/fixtures/access.py`) leaves out of its
counts only the memory search's three time-bound notes, a model-input difference it saw
stays asserted when the asks after it are refused, and `assert_invisible` asks again only
the assistant and asserts the pair it settles on."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration.fixtures.access import (
    _ASKS,
    _MODEL_INPUT,
    FakeWorker,
    Principal,
    Probe,
    _settled,
    _without_time_bound_notes,
    assert_invisible,
    probe_reads,
    registered,
)

LEFT_OUT = (
    "memory.search: query_spellings_skipped (TimeoutError)",
    "memory.search: read_your_writes_unchecked (TimeoutError)",
    "memory.search: read_your_writes_unchecked (the wall budget was spent)",
)
# Notes of a step that may read the copy, or of a failure that is no time bound.
KEPT = (
    "knowledge: mirror_unread",
    "memory.search: read_your_writes_unchecked (BACKEND_UNAVAILABLE: x)",
    "knowledge: coverage_sources_unread (TimeoutError)",
)


def test_only_the_three_time_bound_notes_are_left_out() -> None:
    answer = {"degraded": [*LEFT_OUT, *KEPT], "memory": {"degraded": [*KEPT, *LEFT_OUT]}}

    assert _without_time_bound_notes(answer) == {
        "degraded": list(KEPT),
        "memory": {"degraded": list(KEPT)},
    }


@pytest.mark.parametrize("note", KEPT)
def test_any_other_note_is_counted(note: str) -> None:
    answer = {"degraded": [note], "results": [{"degraded": [note], "score": 1}]}

    assert _without_time_bound_notes(answer) == answer


def test_the_three_strings_outside_a_degraded_list_are_kept() -> None:
    answer = {"notes": list(LEFT_OUT), "degraded": LEFT_OUT[0], "memory": {"degraded": ""}}

    assert _without_time_bound_notes(answer) == answer


def test_a_list_the_left_out_notes_alone_filled_goes_with_them() -> None:
    answer = {
        "degraded": list(LEFT_OUT),
        "memory": {"degraded": [LEFT_OUT[0]], "pool": 1},
        "results": [{"degraded": [LEFT_OUT[2]]}],
    }

    assert _without_time_bound_notes(answer) == {"memory": {"pool": 1}, "results": [{}]}


def test_a_list_that_arrives_empty_goes_too() -> None:
    assert _without_time_bound_notes({"degraded": []}) == {}


def test_an_entry_that_is_no_string_is_kept() -> None:
    answer = {"degraded": [{"n": 1}, None]}

    assert _without_time_bound_notes(answer) == answer


SAME = ({_MODEL_INPUT: 15236, ".x": 1}, {_MODEL_INPUT: 15236, ".x": 1})
INPUT_ONLY = ({_MODEL_INPUT: 15374, ".x": 1}, {_MODEL_INPUT: 15236, ".x": 1})
WIDER = ({_MODEL_INPUT: 15374, ".x": 2}, {_MODEL_INPUT: 15236, ".x": 1})


@pytest.mark.parametrize(
    ("answers", "asks", "settled", "unasked"),
    [
        # Refused in both orgs on the first ask: nothing to compare.
        ([None], _ASKS, None, 0),
        # A difference beside the model input is kept at once.
        ([WIDER, SAME], _ASKS, WIDER, 1),
        # A model-input gap that closes on the next ask.
        ([INPUT_ONLY, SAME, SAME], _ASKS, SAME, 1),
        # A gap that recurs on every ask.
        ([INPUT_ONLY] * _ASKS, _ASKS, INPUT_ONLY, 0),
        # A gap the next ask widens is kept as widened.
        ([INPUT_ONLY, WIDER], _ASKS, WIDER, 0),
        # Refusals after a gap keep the gap, which the caller then asserts.
        ([INPUT_ONLY, None, None], _ASKS, INPUT_ONLY, 0),
        # One equal pair after a refusal settles the gap: the re-ask allows it.
        ([INPUT_ONLY, None, SAME], _ASKS, SAME, 0),
        # `_settled` with one ask calls once.
        ([INPUT_ONLY, SAME], 1, INPUT_ONLY, 1),
    ],
)
def test_the_re_ask_keeps_the_last_pair_it_compared(
    answers: list[Any], asks: int, settled: Any, unasked: int
) -> None:
    pending = iter(answers)

    assert _settled(pending.__next__, asks) == settled
    assert len(list(pending)) == unasked


PROBE_ORG, CONTROL_ORG = "org-probe", "org-control"


class _Probe(Probe):
    """A probe with no server: the `n`th read of `op` in `org` answers 200 with
    `answer(op, org, n)`, and `asked` counts the reads."""

    def __init__(self, answer: Callable[[str, str, int], dict[str, Any]]) -> None:
        super().__init__(
            base="",
            mint=lambda **_: "",
            ch_client=None,
            org=PROBE_ORG,
            control=CONTROL_ORG,
            word="zqxvy",
            title="Zqxvy notes",
            address="notes://zqxvy",
            copy_uri="notes://zqxvy#src-1",
            worker=FakeWorker("", "", PROBE_ORG),
            foreign="org-foreign",
        )
        self.answer = answer
        self.asked: Counter[tuple[str, str]] = Counter()

    def read(self, principal: Principal, op: str, body: dict[str, Any], *, org: str = "") -> Any:
        org = org or self.org
        self.asked[op, org] += 1
        return httpx.Response(200, json=self.answer(op, org, self.asked[op, org]))


def _gap(op: str, calls: int) -> Callable[[str, str, int], dict[str, Any]]:
    """Answers that hold the same in both orgs, but for the model input of `op`, which is
    larger in the probe's org on its first `calls` reads there."""

    def answer(read: str, org: str, n: int) -> dict[str, Any]:
        if read != op:
            return {"results": []}
        wider = org == PROBE_ORG and n <= calls
        return {"completion": {"usage": {"input": 15374 if wider else 15236, "output": 10}}}

    return answer


def test_the_assistant_is_asked_until_its_model_inputs_agree_and_any_other_read_once() -> None:
    probe = _Probe(_gap("assistant.ask", 1))

    assert_invisible(probe, [Principal("ben")])

    expected = Counter(op for op, _ in probe_reads(probe) if registered(op))
    expected["assistant.ask"] = 2
    orgs = (PROBE_ORG, CONTROL_ORG)
    assert probe.asked == {(op, org): n for op, n in expected.items() for org in orgs}


def test_a_model_input_gap_on_every_ask_fails_after_the_last() -> None:
    probe = _Probe(_gap("assistant.ask", _ASKS))

    with pytest.raises(AssertionError, match=r"assistant\.ask.*completion\.usage\.input"):
        assert_invisible(probe, [Principal("ben")])

    assert probe.asked["assistant.ask", PROBE_ORG] == _ASKS
    assert probe.asked["assistant.ask", CONTROL_ORG] == _ASKS


def test_a_model_input_gap_of_another_read_fails_at_once() -> None:
    probe = _Probe(_gap("memory.ask", 1))

    with pytest.raises(AssertionError, match=r"memory\.ask.*completion\.usage\.input"):
        assert_invisible(probe, [Principal("ben")])

    assert probe.asked["memory.ask", PROBE_ORG] == 1
    assert probe.asked["memory.ask", CONTROL_ORG] == 1

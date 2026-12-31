"""Where the helpers of `tests/_inner_run.py` fail a case: `run_inner_cases` on a child that
did not write `<case>: ok` for every parameter or did not end with 0, and `run_each`, the
last statement of such a child, on a parameter that fails. Each child here imports that
module alone and no `server` module."""

from __future__ import annotations

import pytest

from tests._inner_run import run_inner_cases

# A child whose argv says which of its cases it runs and the code it ends with. A case's
# first word says what `one` does for it: nothing, an error of the kind its second word
# names with a message of two lines, or the end of the process with the code that word is.
_PROGRAM = """
import builtins
import os
import sys

from tests._inner_run import run_each

runs, code, *cases = sys.argv[1:]


def one(does, *words):
    if does == 'raises':
        raise getattr(builtins, words[0])('planted\\nin ' + words[1])
    if does == 'ends':
        os._exit(int(words[0]))


run_each(one, {'each': cases, 'all_but_the_last': cases[:-1], 'reversed': cases[::-1]}[runs])
raise SystemExit(int(code))
"""


def _failure(cases: list[str], runs: str = "each", code: int = 0) -> str:
    """The text `run_inner_cases` fails with for the child of `_PROGRAM`."""
    with pytest.raises(AssertionError) as failed:
        run_inner_cases(_PROGRAM, cases, runs, str(code))
    (text,) = failed.value.args
    return text


def test_a_child_that_writes_ok_for_every_parameter_and_ends_with_0_passes() -> None:
    run_inner_cases(_PROGRAM, ["passes-a", "passes-b"], "each", "0")


def test_a_failing_parameter_is_named_with_its_error_and_the_ones_after_it_run() -> None:
    """The error is one line of the child's output, whatever its message holds, between the
    line of the parameter before it and the line of the one after it."""
    lines = _failure(["passes-a", "raises-ValueError-b", "passes-c"]).splitlines()
    assert lines[:4] == [
        "exit code 0",
        "passes-a: ok",
        "raises-ValueError-b: ValueError: planted in b",
        "passes-c: ok",
    ]


@pytest.mark.parametrize("kind", ["SystemExit", "KeyboardInterrupt"])
def test_an_error_that_would_end_the_child_is_its_parameters_line_and_the_next_one_runs(
    kind: str,
) -> None:
    lines = _failure([f"raises-{kind}-a", "passes-b"]).splitlines()
    assert lines[:3] == ["exit code 0", f"raises-{kind}-a: {kind}: planted in a", "passes-b: ok"]


def test_the_name_of_each_failing_parameter_stands_above_its_traceback() -> None:
    """On stderr, which follows the lines of stdout in the failure: each traceback starts
    under its parameter's name and ends with the error as it was raised."""
    lines = _failure(["raises-ValueError-a", "passes-b", "raises-OSError-c"]).splitlines()
    assert lines[:4] == [
        "exit code 0",
        "raises-ValueError-a: ValueError: planted in a",
        "passes-b: ok",
        "raises-OSError-c: OSError: planted in c",
    ]
    first, second = lines.index("raises-ValueError-a:"), lines.index("raises-OSError-c:")
    assert first == 4 and lines[first + 1] == lines[second + 1] == (
        "Traceback (most recent call last):"
    )
    assert lines[second - 2 : second] == ["ValueError: planted", "in a"]
    assert lines[-2:] == ["OSError: planted", "in c"]


def test_a_child_that_ends_inside_a_parameter_fails_with_that_parameters_unfinished_line() -> None:
    """The exit code first, and the name of the parameter the child ended in last: `run_each`
    writes the name before the parameter runs, and a child that hangs is read the same way."""
    assert _failure(["passes-a", "ends-7", "passes-c"]) == "exit code 7\npasses-a: ok\nends-7: "


@pytest.mark.parametrize(
    ("runs", "wrote"),
    [("all_but_the_last", "passes-a: ok\n"), ("reversed", "passes-b: ok\npasses-a: ok\n")],
    ids=["missing", "reordered"],
)
def test_a_missing_line_and_a_reordered_line_each_fail(runs: str, wrote: str) -> None:
    assert _failure(["passes-a", "passes-b"], runs) == f"exit code 0\n{wrote}"


def test_a_child_that_ends_with_a_code_after_ok_for_every_parameter_fails() -> None:
    assert _failure(["passes-a", "passes-b"], code=3) == "exit code 3\npasses-a: ok\npasses-b: ok\n"

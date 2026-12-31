"""Where the helpers of `tests/_inner_run.py` fail a case: `run_inner_cases` on a child that
did not write `<case>: ok` for every parameter or did not end with 0, and `run_each`, the
last statement of such a child, on a parameter that fails; `start_inner` on a child that
ends before it is ready or is not ready at the bound, and `wait_inner` on one that does not
end. No child here imports a `server` module: a child of `run_inner_cases` imports that
module alone, and a child of `start_inner` the standard library."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests._inner_run import run_inner_cases, start_inner, wait_inner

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


posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

# A child that waits for the end of its standard input.
_WAITS = "import sys; sys.stdin.read()"


@pytest.fixture
def held_input() -> Iterator[int]:
    """The reading end of a pipe that stays open until the case ends: the standard input of
    a child that waits (`_WAITS`), so a child a helper left running ends with the case."""
    reads, writes = os.pipe()
    try:
        yield reads
    finally:
        os.close(reads)
        os.close(writes)


def test_a_started_child_that_ends_before_it_is_ready_fails_the_case_with_its_exit_code() -> None:
    ran = []
    ends = [sys.executable, "-S", "-c", "raise SystemExit(4)"]
    with pytest.raises(pytest.fail.Exception) as failed, start_inner(ends, lambda: False):
        ran.append("the block")
    assert failed.value.msg == "the child process ended with exit code 4 before it was ready"
    assert not ran


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[Any]]:
    """Every child `subprocess.Popen` starts in the case, in order."""
    children: list[subprocess.Popen[Any]] = []
    start = subprocess.Popen

    def recorded(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        children.append(start(*args, **kwargs))
        return children[-1]

    monkeypatch.setattr(subprocess, "Popen", recorded)
    return children


@posix
def test_a_started_child_that_is_not_ready_at_the_bound_fails_the_case_and_is_killed(
    monkeypatch: pytest.MonkeyPatch, started: list[subprocess.Popen[Any]], held_input: int
) -> None:
    monkeypatch.setattr("tests._inner_run.INNER_TIMEOUT_S", 0.2)
    waits = [sys.executable, "-S", "-c", _WAITS]
    with (
        pytest.raises(pytest.fail.Exception) as failed,
        start_inner(waits, lambda: False, stdin=held_input),
    ):
        pass
    assert failed.value.msg == "the child process was not ready within its bound of 0.2 s"
    (child,) = started
    assert child.returncode == -signal.SIGKILL


@posix
def test_the_block_of_a_started_child_runs_once_it_is_ready_and_reads_its_exit_code(
    tmp_path: Path, held_input: int
) -> None:
    ready = tmp_path / "ready"
    program = "import sys; open(sys.argv[1], 'w').close(); sys.stdin.read()"
    argv = [sys.executable, "-S", "-c", program, str(ready)]
    with start_inner(argv, ready.exists, stdin=held_input) as child:
        assert ready.exists()
        child.send_signal(signal.SIGTERM)
        assert wait_inner(child) == -signal.SIGTERM


@posix
def test_a_started_child_that_gets_ready_and_ends_between_two_looks_is_ready(
    started: list[subprocess.Popen[Any]], tmp_path: Path
) -> None:
    """`start_inner` reads whether the child ended before it reads the condition. Read
    after it, the end of a child that got ready in between would fail the case."""
    ready = tmp_path / "ready"
    looks: list[bool] = []
    reads, writes = os.pipe()
    with open(reads, "rb") as held, open(writes, "wb") as go:

        def looked() -> bool:
            looks.append(ready.exists())
            if len(looks) == 1:
                # The child goes on from here: it writes the file and ends before the
                # second look.
                go.close()
                started[0].wait()
            return looks[-1]

        program = "import sys; sys.stdin.read(); open(sys.argv[1], 'w').close()"
        argv = [sys.executable, "-S", "-c", program, str(ready)]
        with start_inner(argv, looked, stdin=held) as child:
            assert looks == [False, True]
            assert wait_inner(child) == 0


@posix
def test_a_started_child_that_runs_when_its_block_raises_is_killed(
    started: list[subprocess.Popen[Any]], held_input: int
) -> None:
    """The block's error leaves `start_inner` as raised, as a failing assertion of a case
    does, and the child does not outlive the block."""
    waits = [sys.executable, "-S", "-c", _WAITS]
    error = RuntimeError("the block's error")
    with (
        pytest.raises(RuntimeError) as raised,
        start_inner(waits, lambda: True, stdin=held_input),
    ):
        raise error
    assert raised.value is error
    (child,) = started
    assert child.returncode == -signal.SIGKILL


@posix
def test_a_started_child_that_does_not_end_fails_the_case_at_the_bound_and_is_killed(
    monkeypatch: pytest.MonkeyPatch, held_input: int
) -> None:
    """The failure carries no expired wait as its context, and the child runs until the
    block ends."""
    monkeypatch.setattr("tests._inner_run.INNER_TIMEOUT_S", 0.2)
    waits = [sys.executable, "-S", "-c", _WAITS]
    with start_inner(waits, lambda: True, stdin=held_input) as child:
        with pytest.raises(pytest.fail.Exception) as failed:
            wait_inner(child)
        assert child.poll() is None
    assert failed.value.msg == "the child process ran past its bound of 0.2 s"
    assert failed.value.__context__ is None
    assert child.returncode == -signal.SIGKILL

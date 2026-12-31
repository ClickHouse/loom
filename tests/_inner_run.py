"""The bound of a Python process a test starts that imports the server: an inner pytest run
(`pytester.runpytest_subprocess(..., timeout=INNER_TIMEOUT_S)`) or a child of
`subprocess.run` (`run_inner`).

The import takes seconds on an idle host and minutes on a loaded one, and the bound is far
above both. A child that hangs fails its own case at the bound, and a child of `run_inner`
fails it with what it wrote; without a bound the job that runs the case ends at the job's
limit, with no output of the child.

A case with parameters starts one child for all of them (`run_inner_cases`, with `run_each`
as the last statement of the child's program): the import is paid once a case, and a child
that hangs costs the bound once, with the parameter it hangs on at the end of its output.
"""

from __future__ import annotations

import subprocess
import sys
import traceback
from collections.abc import Callable, Sequence
from typing import Any

import pytest

INNER_TIMEOUT_S = 600


def run_inner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """`argv` run to its end as a child process, with its output captured as text. A child
    that runs past `INNER_TIMEOUT_S` is killed, and the case fails with its output so far."""
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=INNER_TIMEOUT_S, **kwargs
        )
    except subprocess.TimeoutExpired as expired:
        wrote = _text(expired.stdout) + _text(expired.stderr)
    # After the handler, so the failure carries no expired run as its context: the text of
    # that one is the whole command line, a `-c` program included.
    pytest.fail(
        f"the child process ran past its bound of {INNER_TIMEOUT_S} s; its output so far:\n{wrote}"
    )


def _text(stream: str | bytes | None) -> str:
    """One stream of an expired run: bytes even from a child opened as text, and None when
    the child wrote nothing to it."""
    if stream is None:
        return ""
    return stream.decode(errors="replace") if isinstance(stream, bytes) else stream


def run_inner_cases(program: str, cases: Sequence[str], *args: str) -> None:
    """`program` run once as a child of `run_inner`, for every one of `cases`: its argv is
    `args` and then the cases, and it ends with `run_each(one, <the cases of its argv>)`.
    Fails unless the child wrote `<case>: ok` for each case, in order, and ended with 0;
    the failure carries the child's exit code and what it wrote."""
    result = run_inner([sys.executable, "-c", program, *args, *cases])
    written = f"exit code {result.returncode}\n{result.stdout}{result.stderr}"
    assert result.stdout.splitlines() == [f"{case}: ok" for case in cases], written
    assert result.returncode == 0, written


def run_each(one: Callable[..., None], cases: Sequence[str]) -> None:
    """In the child of `run_inner_cases`: `one(*case.split("-"))` for each case, and one line
    a case on stdout, `<case>: ok` or `<case>: ` and the error that left `one`, whose
    traceback goes to stderr under the case's name. The name is written to stdout before
    `one` starts, so the output of a child that hangs ends with the case it hangs on. `one`
    keeps nothing from a case for the next: it sets what it replaces anew and runs an event
    loop of its own."""
    for case in cases:
        print(f"{case}: ", end="", flush=True)
        try:
            one(*case.split("-"))
        except BaseException as error:  # noqa: BLE001 — a fatal is this case's line; the next runs
            print(f"{type(error).__name__}: {error}".replace("\n", " "), flush=True)
            print(f"{case}:", file=sys.stderr)
            traceback.print_exc()
        else:
            print("ok", flush=True)

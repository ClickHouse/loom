"""The bound of a Python process a test starts that imports the server: an inner pytest run
(`pytester.runpytest_subprocess(..., timeout=INNER_TIMEOUT_S)`), a child of
`subprocess.run` (`run_inner`), or a child the case acts on while it runs (`start_inner`).

The import takes seconds on an idle host and minutes on a loaded one, and the bound is far
above both. A child that hangs fails its own case at the bound, and a child of `run_inner`
fails it with what it wrote; without a bound the job that runs the case ends at the job's
limit, with no output of the child.

A case with parameters starts one child for all of them (`run_inner_cases`, with `run_each`
as the last statement of the child's program): the import is paid once a case, and a child
that hangs costs the bound once, with the parameter it hangs on at the end of its output.

A case that acts on its child while it runs, such as one that sends it a signal, starts it
with `start_inner` and reads its exit code with `wait_inner`: the wait for the child to be
ready and the wait for its end are both bounded, and a child the case leaves running is
killed.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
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


@contextlib.contextmanager
def start_inner(
    argv: list[str], ready: Callable[[], object], **kwargs: Any
) -> Iterator[subprocess.Popen[Any]]:
    """`argv` started as a child process for a case that acts on it while it runs, such as
    one that sends it a signal. The block runs once `ready()` holds, which the child's
    program brings about (a file it writes). A child that ends before that fails the case,
    as does one that is not ready within `INNER_TIMEOUT_S`, and a child that runs when the
    block ends is killed. `wait_inner` reads the child's exit code under the same bound."""
    child = subprocess.Popen(argv, **kwargs)
    try:
        bound = time.monotonic() + INNER_TIMEOUT_S
        while True:
            # Read before the condition: a child that got ready and then ended is ready.
            ended = child.poll()
            if ready():
                break
            if ended is not None:
                pytest.fail(f"the child process ended with exit code {ended} before it was ready")
            if time.monotonic() > bound:
                pytest.fail(
                    f"the child process was not ready within its bound of {INNER_TIMEOUT_S} s"
                )
            time.sleep(0.05)
        yield child
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def wait_inner(child: subprocess.Popen[Any]) -> int:
    """The exit code of a child of `start_inner`, waited for to its end. A child that runs
    past `INNER_TIMEOUT_S` fails the case, and `start_inner` kills it."""
    try:
        return child.wait(timeout=INNER_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        pass
    # After the handler, as in `run_inner`: the expired wait's text is the whole command line.
    pytest.fail(f"the child process ran past its bound of {INNER_TIMEOUT_S} s")

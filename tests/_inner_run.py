"""The bound of a Python process a test starts that imports the server: an inner pytest run
(`pytester.runpytest_subprocess(..., timeout=INNER_TIMEOUT_S)`) or a child of
`subprocess.run` (`run_inner`).

The import takes seconds on an idle host and minutes on a loaded one, and the bound is far
above both. A child that hangs fails its own case at the bound, and a child of `run_inner`
fails it with what it wrote; without a bound the job that runs the case ends at the job's
limit, with no output of the child.
"""

from __future__ import annotations

import subprocess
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

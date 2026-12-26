"""The MCP conformance suite: the published suite of the protocol's server scenarios,
pinned with its lockfile in `source_worker/conformance-suite/` and installed there by
`npm ci --ignore-scripts`, run against a server's URL.

A run judges the server at SPEC_VERSION. With a baseline, the YAML file of the scenarios
expected to fail, the suite fails on a scenario that fails and is not listed and on one
that passes and is: a stale entry fails too, so the baseline cannot rot. A result is a
code. What the suite prints, which names the scenario that failed and can carry the
server's text, goes to a file the caller names, or nowhere; it is never logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import IO, Final, Literal

from .harness import CheckResult

log = logging.getLogger(__name__)

# Not a setting: the revision the worker's MCP client asks for, which the pinned suite
# judges. An upgrade of the client that moves it moves the suite and its baseline.
SPEC_VERSION: Final = "2025-11-25"
# Not a setting: the scenarios a run makes against a real upstream, each a read, never a
# scenario that calls a tool.
LIVE_SCENARIOS: Final = ("server-initialize", "tools-list")
SUITE_TIMEOUT_S: Final = 120  # not a setting: one run's bound, every scenario included
CHECK: Final = "mcp_conformance"  # the name of the check a run reports
# The suite's command, where `npm ci` installs it.
SUITE_COMMAND: Final = Path("node_modules", ".bin", "conformance")


def _check(outcome: Literal["passed", "failed", "not_run"], reason: str = "") -> CheckResult:
    return CheckResult(CHECK, outcome, reason)


async def run_suite(
    url: str,
    *,
    suite_dir: Path,
    scenarios: Sequence[str] | None,
    baseline: Path | None,
    output: Path | None = None,
) -> CheckResult:
    """Run the suite installed in `suite_dir` against the server at `url`: each of
    `scenarios`, or the active suite for None, against `baseline` when one is given.
    `passed` when every run exits 0; `failed` with `exit_<code>` for the first that does
    not (1: a new failure or a stale baseline entry), or `timeout` past SUITE_TIMEOUT_S,
    when the run is killed; `not_run` with `node_missing` when no `node` is on the path,
    or `suite_missing` when the suite is not installed or its command cannot be run. The
    suite runs in a temporary directory with the path alone in its environment, so it
    reads no credential of the caller's. What it prints is appended to `output`, and
    discarded for None."""
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    commands = _commands(url, suite_dir, scenarios, baseline, path=env["PATH"])
    if isinstance(commands, CheckResult):
        return _logged(commands)
    deadline = asyncio.get_running_loop().time() + SUITE_TIMEOUT_S
    with (
        tempfile.TemporaryDirectory(prefix="mcp-conformance-") as scratch,
        _printed_to(output) as printed,
    ):
        for command in commands:
            code = await _exit_code(command, cwd=scratch, env=env, out=printed, deadline=deadline)
            if code is None:
                return _logged(_check("failed", "timeout"))
            if code != 0:
                return _logged(_check("failed", f"exit_{code}"))
    return _logged(_check("passed"))


def _printed_to(output: Path | None) -> IO[bytes]:
    """Where what the suite prints goes: appended to `output`, or nowhere for None."""
    return open(os.devnull if output is None else output, "ab")


def _commands(
    url: str, suite_dir: Path, scenarios: Sequence[str] | None, baseline: Path | None, *, path: str
) -> list[list[str]] | CheckResult:
    """Each run's command line, or the check of a suite that cannot run."""
    if shutil.which("node", path=path) is None:
        return _check("not_run", "node_missing")
    command = suite_dir.resolve() / SUITE_COMMAND
    if not command.is_file() or not os.access(command, os.X_OK):
        return _check("not_run", "suite_missing")
    judged = [str(command), "server", "--url", url, "--spec-version", SPEC_VERSION]
    expected = [] if baseline is None else ["--expected-failures", str(baseline.resolve())]
    chosen = [["--scenario", one] for one in scenarios] if scenarios is not None else [[]]
    return [[*judged, *one, *expected] for one in chosen]


async def _exit_code(
    command: list[str], *, cwd: str, env: dict[str, str], out: IO[bytes], deadline: float
) -> int | None:
    """The command's exit code, what it prints written to `out`; None when it ran past
    `deadline`. Past its time, or when the wait is cancelled (an interrupt of the caller
    included), it and every process it started are killed: it runs in a session of its
    own, so no signal the caller gets reaches it."""
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout_at(deadline):
            return await process.wait()
    except TimeoutError:
        return None
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):  # it ended as it was stopped
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()


def _logged(result: CheckResult) -> CheckResult:
    log.info("mcp conformance outcome=%s reason=%s", result.outcome, result.reason)
    return result

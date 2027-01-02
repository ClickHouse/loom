"""`pytest -p tests._leakage_section --leakage-section FILE`: the content scale ladder's
leakage section (`bench/content_scale_gates.py` `leakage`), from a run of
tests/integration/test_cross_principal_leakage.py on the ladder's stack:
`{"cross_org_reads": n, "ran": m, "left_out": [case, ...]}`.

n is the number of the file's cases that failed or errored. A case fails on a response that
holds another tenant's canary, or on a status the suite takes for a leak of another kind,
and the suite cannot tell a case that never reached its check from one that leaked, so
either counts. m is the number of its cases that ran, and `left_out` names the test
functions of those the run deselected (`--deselect`, `-k`, `-m`), as the gate's list does:
each fails the gate unless the gate lists it with the reason the stack cannot serve it.

A skipped case proved nothing, so every case must run: the file named is removed as the run
starts and written only when the run finished, a case of the leakage file ran and none
skipped. An interrupted run, or one with a skip, leaves no section, and the gate fails it as
not measured; the run's summary gives each skip reason once, with its cases under it. The
run names the file whole and runs without xdist, whose workers deselect where this plugin
cannot see it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

SUITE = "test_cross_principal_leakage.py"


def _case(nodeid: str) -> str | None:
    """The case's name within the leakage file, without its parameter id, or None for
    another file's case."""
    path, _, name = nodeid.partition("::")
    return name.partition("[")[0] if Path(path).name == SUITE else None


def _skip_reason(report: pytest.TestReport) -> str:
    """The reason pytest gives a skip, or `xfail <reason>` for an expected failure, which
    the report also marks skipped. A skip's report holds (path, line, 'Skipped: <reason>');
    an expected failure's holds a traceback, and its reason is in `wasxfail`."""
    if isinstance(report.longrepr, tuple):
        return str(report.longrepr[2]).removeprefix("Skipped: ")
    return f"xfail {getattr(report, 'wasxfail', '')}".rstrip()


class _Count:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.ran: set[str] = set()
        self.failed: set[str] = set()
        self.skipped: dict[str, str] = {}
        self.left_out: set[str] = set()

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.left_out.update(c for item in items if (c := _case(item.nodeid)) is not None)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if _case(report.nodeid) is None:
            return
        if report.skipped:
            self.skipped[report.nodeid] = _skip_reason(report)
        elif report.failed:
            self.failed.add(report.nodeid)
        elif report.when == "call":
            self.ran.add(report.nodeid)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        finished = exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED)
        if finished and (self.ran or self.failed) and not self.skipped:
            section = {
                "cross_org_reads": len(self.failed),
                "ran": len(self.ran | self.failed),
                "left_out": sorted(self.left_out),
            }
            self.out.write_text(json.dumps(section) + "\n")

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if not self.skipped:
            return
        terminalreporter.write_line(
            f"tests._leakage_section: {len(self.skipped)} skipped in {SUITE}, so no "
            "leakage section was written: run them on a stack that has what they need, or "
            "--deselect those it cannot run",
            red=True,
        )
        # One line per reason, as a stack that lacks one thing skips many cases for it.
        by_reason: dict[str, list[str]] = {}
        for nodeid, reason in sorted(self.skipped.items()):
            by_reason.setdefault(reason, []).append(nodeid.partition("::")[2])
        for reason, cases in sorted(by_reason.items()):
            terminalreporter.write_line(f"  {reason} ({len(cases)}):", red=True)
            for case in cases:
                terminalreporter.write_line(f"    {case}", red=True)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--leakage-section",
        metavar="FILE",
        help="write the leakage file's failed cases as the content scale ladder's leakage section",
    )


def pytest_configure(config: pytest.Config) -> None:
    out = config.getoption("leakage_section")
    if out is None:
        return
    # Cases named by id leave the others uncollected rather than deselected.
    if any(_case(arg) for arg in config.args):
        raise pytest.UsageError(f"--leakage-section: name {SUITE} whole, not cases of it")
    if getattr(config.option, "dist", "no") != "no":
        raise pytest.UsageError("--leakage-section: run without xdist")
    path = Path(out)
    path.unlink(missing_ok=True)
    config.pluginmanager.register(_Count(path), "leakage-section")

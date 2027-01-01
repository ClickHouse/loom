"""`pytest -p tests._leakage_section --leakage-section FILE`: the content scale ladder's
leakage section, `{"cross_org_reads": n}` (`bench/content_scale_gates.py` `leakage`), from
a run of tests/integration/test_cross_principal_leakage.py on the ladder's stack.

n is the number of the file's cases that failed or errored. A case fails on a response that
holds another tenant's canary, or on a status the suite takes for a leak of another kind,
and the suite cannot tell a case that never reached its check from one that leaked, so
either counts. A skipped case reads nothing and counts nothing. The file named is removed
as the run starts and written only when a case of the leakage file ran, so a run in which
none did leaves no section, and the gate fails it as not measured.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

SUITE = "test_cross_principal_leakage.py"


class _Count:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.ran: set[str] = set()
        self.failed: set[str] = set()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if Path(report.nodeid.split("::", 1)[0]).name != SUITE:
            return
        if report.failed:
            self.failed.add(report.nodeid)
        if report.when == "call" and not report.skipped:
            self.ran.add(report.nodeid)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self.ran or self.failed:
            self.out.write_text(json.dumps({"cross_org_reads": len(self.failed)}) + "\n")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--leakage-section",
        metavar="FILE",
        help="write the leakage file's failed cases as the content scale ladder's leakage section",
    )


def pytest_configure(config: pytest.Config) -> None:
    out = config.getoption("leakage_section")
    # An xdist worker's reports reach the controller, which counts and writes.
    if out is None or hasattr(config, "workerinput"):
        return
    path = Path(out)
    path.unlink(missing_ok=True)
    config.pluginmanager.register(_Count(path), "leakage-section")

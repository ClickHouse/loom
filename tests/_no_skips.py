"""`pytest -p tests._no_skips`: a run that fails when a test was skipped or none passed.

Each nightly ClickHouse job (`.github/workflows/clickhouse-nightly.yml`) runs one file, the
only evidence for what that file covers, and its fixtures skip while the stack the job
starts does not answer or a setting it exports is missing: there a skip is a failure, not a
green job.
"""

from __future__ import annotations

from typing import Any

import pytest


class _Ran:
    def __init__(self) -> None:
        self.passed = self.skipped = 0

    def missed(self) -> bool:
        return bool(self.skipped) or not self.passed

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.skipped += 1
        elif report.passed and report.when == "call":
            self.passed += 1

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if exitstatus == pytest.ExitCode.OK and self.missed():
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if self.missed():
            terminalreporter.write_line(
                f"tests._no_skips: {self.passed} passed and {self.skipped} skipped: "
                "every case must run",
                red=True,
            )


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(_Ran(), "no-skips")

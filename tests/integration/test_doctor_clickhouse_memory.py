"""`loom doctor`'s `clickhouse_memory` line against the ClickHouse server under test."""

from __future__ import annotations

import pytest

from server.cli import doctor
from server.settings import settings

pytestmark = [
    # How a server derives the limit it reports differs by release.
    pytest.mark.oldest_clickhouse,
    pytest.mark.lite_differs("Loom Lite's doctor skips the line: its engine is no server"),
    pytest.mark.usefixtures("ch_target_required"),
]


def test_the_memory_line_reads_the_limit_of_the_server_that_answers() -> None:
    """Fails when a real server refuses the statement, answers no row for it, or answers
    the configuration's 0 where it applies a limit, none of which the unit cases can
    show: the line then says it could not read the limit, or that the server sets none."""
    name, grade, detail = doctor._doctor_clickhouse_memory_check(settings)

    assert name == "clickhouse_memory" and grade in (doctor.PASS, doctor.WARN)
    assert detail.startswith("max_server_memory_usage is "), detail

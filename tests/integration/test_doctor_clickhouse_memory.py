"""`loom doctor`'s `clickhouse_memory` line against the ClickHouse server under test."""

from __future__ import annotations

from typing import Any

from server.cli import doctor
from server.settings import settings


def test_the_memory_line_reads_the_limit_of_the_server_that_answers(ch_client: Any) -> None:
    """Fails when a real server refuses the statement or answers no row for it, which the
    unit cases cannot show: the line then says it could not read the limit."""
    name, grade, detail = doctor._doctor_clickhouse_memory_check(settings)

    assert name == "clickhouse_memory" and grade in (doctor.PASS, doctor.WARN)
    limits = ("max_server_memory_usage is ", "the server sets no memory limit")
    assert detail.startswith(limits), detail

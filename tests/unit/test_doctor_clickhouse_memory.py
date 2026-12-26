"""The `clickhouse_memory` doctor line: a ClickHouse server whose memory limit is below the
one a server that sees the documented 4 GiB of memory sets itself."""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import doctor
from tests.unit import clickhouse_local

ROOT = Path(__file__).resolve().parents[2]
GIB = 2**30
MIB = 2**20
_SERVER = SimpleNamespace(storage="clickhouse", ch_user="loom_app")
_LITE = SimpleNamespace(storage="chdb")


def _limit(monkeypatch: pytest.MonkeyPatch, value: object) -> list[tuple[str, dict[str, Any]]]:
    """The server answers `value` as its limit; returns the statements the line sends."""
    asked: list[tuple[str, dict[str, Any]]] = []

    def rows(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, object]]:
        asked.append((sql, params))
        return [{"bytes": value}]

    monkeypatch.setattr(doctor, "_doctor_ch_query", rows)
    return asked


@pytest.mark.parametrize(
    ("limit", "grade", "says"),
    [
        # The value arrives as text: the statement selects the setting's string as it is.
        (str(2 * GIB), doctor.WARN, "max_server_memory_usage is 2048 MiB, below the 3686 MiB"),
        (str(4 * GIB), doctor.PASS, "max_server_memory_usage is 4096 MiB"),
        # A server limits itself to nine tenths of the memory it sees unless its
        # configuration sets a limit: one that sees 4 GiB reads 3686 MiB, one with 3 GiB 2764.
        (str(int(4 * GIB * 0.9)), doctor.PASS, "max_server_memory_usage is 3686 MiB"),
        (
            str(int(3 * GIB * 0.9)),
            doctor.WARN,
            "max_server_memory_usage is 2764 MiB, below the 3686",
        ),
        # One byte under the least whole MiB that passes: the two values printed differ.
        (
            str(3686 * MIB - 1),
            doctor.WARN,
            "max_server_memory_usage is 3685 MiB, below the 3686 MiB",
        ),
        ("0", doctor.PASS, "no memory limit"),
        # A value that is no number is not a limit of 0: the read failed.
        ("auto", doctor.WARN, "could not read system.server_settings"),
    ],
)
def test_the_memory_line(
    monkeypatch: pytest.MonkeyPatch, limit: str, grade: str, says: str
) -> None:
    asked = _limit(monkeypatch, limit)
    name, got, detail = doctor._doctor_clickhouse_memory_check(_SERVER)
    assert (name, got) == ("clickhouse_memory", grade) and says in detail
    assert asked == [(doctor._CH_MEMORY_SQL + " FORMAT JSONEachRow", {})]


def test_a_warning_names_the_minimum_and_the_section_that_documents_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _limit(monkeypatch, 2 * GIB)
    detail = doctor._doctor_clickhouse_memory_check(_SERVER)[2]
    assert "the minimum of 4 GiB" in detail
    assert "docs/operations/deployment.md#clickhouse-requirements" in detail
    page = (ROOT / "docs/operations/deployment.md").read_text()
    section = page.split("\n## ClickHouse requirements\n", 1)[1].split("\n## ", 1)[0]
    assert "`clickhouse_memory`" in section


def test_a_failed_read_warns_and_names_the_grant_a_refused_read_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The doctor's read raises the HTTP client's status error, whose text runs over two
    lines: the line prints it on one, after the grant."""
    import httpx

    url = "http://ch:8123/?log_comment=cli.doctor"

    def refused(*_: object) -> list[dict[str, object]]:
        raise httpx.HTTPStatusError(
            f"Client error '403 Forbidden' for url '{url}'\nFor more information check: "
            "https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403",
            request=httpx.Request("POST", url),
            response=httpx.Response(403),
        )

    monkeypatch.setattr(doctor, "_doctor_ch_query", refused)
    assert doctor._doctor_clickhouse_memory_check(_SERVER) == (
        "clickhouse_memory",
        doctor.WARN,
        "could not read system.server_settings (if the server refused the read, an admin "
        "can run GRANT SELECT ON system.server_settings TO `loom_app`): Client error "
        f"'403 Forbidden' for url '{url}' For more information check: "
        "https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403",
    )


def test_a_server_that_lists_no_limit_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_doctor_ch_query", lambda *_: [])
    assert doctor._doctor_clickhouse_memory_check(_SERVER) == (
        "clickhouse_memory",
        doctor.WARN,
        "could not read system.server_settings: it holds no max_server_memory_usage",
    )


def test_the_line_is_skipped_when_clickhouse_does_not_answer() -> None:
    lines = {name: (grade, detail) for name, grade, detail in doctor._doctor_ch_read_checks(None)}
    assert lines["clickhouse_memory"] == (doctor.PASS, "skipped (ClickHouse not reachable)")


def test_a_clickhouse_that_answers_gets_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the check leaves the lines of a ClickHouse that answers, which the list
    of skipped lines would still name."""
    source = inspect.getsource(doctor._doctor_ch_read_checks)
    for name in set(re.findall(r"\b(_doctor_\w+)\(", source)) - {"_doctor_ch_read_checks"}:
        monkeypatch.setattr(doctor, name, lambda *_a, n=name: (n, doctor.PASS, ""))
    lines = doctor._doctor_ch_read_checks(_SERVER)
    assert ("_doctor_clickhouse_memory_check", doctor.PASS, "") in lines


def test_loom_lite_reads_no_limit_and_passes_as_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_: object) -> list[dict[str, object]]:
        raise AssertionError("the read reaches a ClickHouse server, which Lite's engine is not")

    monkeypatch.setattr(doctor, "_doctor_ch_query", never)
    assert doctor._doctor_clickhouse_memory_check(_LITE) == (
        "clickhouse_memory",
        doctor.PASS,
        "skipped (Loom Lite's engine runs in the Loom process)",
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_engine_with_no_limit_configured_answers_the_limit_it_applies() -> None:
    """`system.server_settings` holds the limit in force, which the engine derives from the
    memory it sees where its configuration sets none, and not the configuration's 0."""
    [row] = clickhouse_local.run([], doctor._CH_MEMORY_SQL)
    assert int(row["bytes"]) > 0


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_statement_sends_a_value_that_is_no_number_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the statement turns a value it cannot parse into 0, which the line
    would read as a server that sets no limit."""
    setting = "(SELECT 'max_server_memory_usage' AS name, 'auto' AS value)"
    rows = clickhouse_local.run(
        [], doctor._CH_MEMORY_SQL.replace("system.server_settings", setting)
    )
    monkeypatch.setattr(doctor, "_doctor_ch_query", lambda *_: rows)

    name, grade, detail = doctor._doctor_clickhouse_memory_check(_SERVER)

    assert (name, grade) == ("clickhouse_memory", doctor.WARN)
    assert detail.startswith("could not read system.server_settings")

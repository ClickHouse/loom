"""The run record's volume harness writes only under an org of its own."""

from __future__ import annotations

import argparse

import pytest

from bench import scale_run_reads


def test_an_org_of_the_harness_s_own_is_taken() -> None:
    assert scale_run_reads.scale_org("scale-run-reads-1a") == "scale-run-reads-1a"


@pytest.mark.parametrize("org", ["acme", "scale-", "scale-x'; DROP TABLE t", "Scale-a"])
def test_any_other_org_is_refused(org: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        scale_run_reads.scale_org(org)


def test_the_org_is_quoted_in_every_statement() -> None:
    for sql in scale_run_reads.day_statements("scale-a", 0, scale=0.01):
        assert "SELECT 'scale-a', " in sql


@pytest.mark.parametrize("day", [0, 3])
def test_a_day_s_rows_are_stamped_within_the_day_before_it_never_ahead(day: int) -> None:
    """Day 0 ends now: no row is stamped in the future, where retention would keep it a
    day longer than a row read now."""
    stamp = f"now64(3) - INTERVAL {day + 1} DAY + toIntervalMillisecond(number % 86400000)"
    statements = scale_run_reads.day_statements("scale-a", day, scale=0.01)
    assert all(sql.count(stamp) == 2 for sql in statements), "first_read_at and expires_at"
    assert f"run % {scale_run_reads.BOTS})" in statements[0]


def test_the_bytes_a_row_divide_by_every_row_the_table_holds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second run against the same store reads the parts of both: its bytes a row
    divide by the rows they hold, never by the rows this run wrote."""
    from types import SimpleNamespace
    from typing import Any

    from bench import scale_load

    counts = [0, 10]  # this run's org before and after: 10 rows written

    class _CH:
        def query(self, sql: str, params: Any = None) -> Any:
            if "system.parts" in sql:
                return SimpleNamespace(result_rows=[(4_000, 20)])
            return SimpleNamespace(result_rows=[(counts.pop(0),)])

        def command(self, sql: str, settings: Any = None) -> None:
            return None

    monkeypatch.setattr(scale_load, "harness_env", lambda env: {})
    monkeypatch.setattr(scale_load, "ch_client", lambda env: _CH())
    scale_run_reads.run(argparse.Namespace(env=None, org="scale-a", days=1, scale=0.01))
    assert "4,000 for 20 rows (200.0 a row)" in capsys.readouterr().out

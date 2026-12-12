"""The session word-statistics migrations: the backfill's precheck, and the views, the
backfill and the rebuild spelling one statistics SELECT."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import pytest

from server.core import bm25
from server.core.schema import prechecks
from server.core.schema.migrate import _unnumbered
from server.memory.store.term_freq import _SESSION_CORPORA

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
SCHEMA = Path(__file__).resolve().parents[2] / "schemas" / "schema.sql"


class _Server:
    """The migration client's `query`: whether the statistics table exists, its global
    marker, and the rows part metadata counts."""

    def __init__(self, *, table: bool, marked: int, rows: int) -> None:
        self.answers = {"system.tables": [("session_term_freq",)] if table else []}
        self.answers["corpus = {c:String}"] = [(marked,)]
        self.answers["system.parts"] = [(rows,)]
        self.asked: list[str] = []

    def query(self, sql: str, parameters: Any = None) -> Any:
        self.asked.append(sql)
        rows = next(v for k, v in self.answers.items() if k in sql)
        return type("R", (), {"result_rows": rows})()


def _check(server: _Server) -> None:
    prechecks.PRECHECKS["session_term_backfill.sql"](cast(Any, server))


def test_the_backfill_precheck_is_registered_under_the_backfill_file() -> None:
    [backfill] = MIGRATIONS.glob("*_session_term_backfill.sql")
    assert _unnumbered(backfill.name) in prechecks.PRECHECKS


def test_backfill_precheck_refuses_past_limit() -> None:
    over = prechecks.SESSION_BACKFILL_MAX_ROWS + 1
    with pytest.raises(RuntimeError) as refused:
        _check(_Server(table=True, marked=0, rows=over))
    message = str(refused.value)
    assert f"{over:,} turns are too many to backfill at boot" in message
    assert "run loom lexical-stats-rebuild --backfill (resumable; about" in message
    assert f"{prechecks.SESSION_BACKFILL_MIN_PER_100M} min per 100M turns" in message
    # a dry run against a server that has not made the table yet reads the rows too
    with pytest.raises(RuntimeError):
        _check(_Server(table=False, marked=0, rows=over))


def test_the_backfill_runs_at_boot_within_the_limit_or_once_marked() -> None:
    _check(_Server(table=True, marked=0, rows=prechecks.SESSION_BACKFILL_MAX_ROWS))
    marked = _Server(table=True, marked=1, rows=10**12)
    _check(marked)
    assert not any("system.parts" in sql for sql in marked.asked)


def test_backfill_rate_measured() -> None:
    assert prechecks.SESSION_BACKFILL_MIN_PER_100M != 0


def _statements(text: str) -> list[str]:
    """Each SELECT statement on one line, without parentheses: the dumped schema adds
    them around every condition."""
    return [_plain(s) for s in text.split(";") if "SELECT" in s]


def _plain(sql: str) -> str:
    return re.sub(r"[()]", "", " ".join(sql.split()))


@pytest.mark.parametrize("corpus", list(_SESSION_CORPORA))
def test_the_views_the_backfill_and_the_rebuild_count_the_same_turns(corpus: str) -> None:
    table, at, key, live = _SESSION_CORPORA[corpus]
    view = next(
        s
        for s in _statements(SCHEMA.read_text())
        if f"VIEW IF NOT EXISTS loom.{corpus}_term_freq_mv" in s
    )
    [backfill_file] = MIGRATIONS.glob("*_session_term_backfill.sql")
    backfill = next(s for s in _statements(backfill_file.read_text()) if f"'{corpus}'" in s)
    for sql in (view, backfill):
        assert f"FROM {table}" in sql and f"toYYYYMM{at} AS month" in sql
        assert _plain(f"{key} AS k") in sql and _plain(live) in sql
        # the turn's length and its distinct terms, both of bm25.MIN_TERM_LEN bytes or more
        assert re.findall(r"lengtht >= (\d+)", sql) == [str(bm25.MIN_TERM_LEN)] * 2

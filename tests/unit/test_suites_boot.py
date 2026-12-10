"""The copy a server process runs before it serves the regression suites from Postgres
alone: it refuses while a ClickHouse-only build serves, waits until no insert of one can
still land, copies what such builds left under each namespace's suite lock and records
the boot (docs/architecture/rolling-upgrades.md, rule 161)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import instances, pg, rmt_carry
from server.knowledge.app import suites_boot
from server.knowledge.store import pg_suites, suite_copies

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


class _Boot:
    """Postgres, the instances table and the ClickHouse suite tables as the copy sees
    them, every step in one `log`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[str] = []
        self.marker: datetime | None = None
        self.below: list[tuple[int, bool]] = [(10**12, False)]
        self.namespaces: list[tuple[str, str]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.starts: list[datetime | None] = []
        self.ch_error: Exception | None = None
        self.closed: tuple[str, tuple[Any, ...]] = ("", ())
        boot = self

        class _Conn:
            async def fetchrow(self, sql: str, *a: Any) -> Any:
                return {"copied_through": boot.marker, "pg_only_since": None}

            async def fetchval(self, sql: str, *a: Any) -> Any:
                return NOW

            async def fetch(self, sql: str, *a: Any, **k: Any) -> list[Any]:
                return [{"k": 7}]

            async def execute(self, sql: str, *a: Any, **k: Any) -> str:
                if "pg_advisory_xact_lock_shared" in sql:
                    boot.log.append("lock shared")
                elif sql.startswith("INSERT INTO loom.suites_backfill"):
                    boot.log.append("close")
                    boot.closed = (sql, a)
                return "OK"

        @asynccontextmanager
        async def transaction() -> AsyncIterator[Any]:
            yield _Conn()

        async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
            assert migration == suites_boot.SUITE_IDS_MIGRATION
            self.log.append("read below")
            return self.below.pop(0) if len(self.below) > 1 else self.below[0]

        async def sleep(s: float) -> None:
            self.log.append(f"sleep {s:.0f}")

        async def namespaces(start: Any, after: Any, *, ch: Any = None) -> Any:
            if self.ch_error is not None:
                raise self.ch_error
            self.starts.append(start)
            return [ns for ns in self.namespaces if ns > after]

        async def page(table: str, org: str, ns: str, start: Any, after: Any, **k: Any) -> Any:
            self.log.append(f"read {table} {ns}")
            return self.rows.get(table, []) if after is None else []

        async def copy(conn: Any, table: str, org: str, ns: str, rows: Any) -> int:
            self.log.append(f"copy {table} {len(rows)}")
            return len(rows)

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "transaction", transaction)
        monkeypatch.setattr(instances, "read_below", read_below)
        monkeypatch.setattr(instances, "live_window_s", lambda: 30.0)
        monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 60.0)
        monkeypatch.setattr(suites_boot.asyncio, "sleep", sleep)
        monkeypatch.setattr(suite_copies, "tail_namespaces", namespaces)
        monkeypatch.setattr(suite_copies, "tail_page", page)
        monkeypatch.setattr(pg_suites, "copy", copy)

    def run(self) -> int:
        return asyncio.run(suites_boot.copy_at_boot(object()))


@pytest.fixture
def boot(monkeypatch: pytest.MonkeyPatch) -> _Boot:
    return _Boot(monkeypatch)


def test_the_migration_number_names_the_ids_migration() -> None:
    n = suites_boot.SUITE_IDS_MIGRATION
    assert list((ROOT / "schemas" / "migrations").glob(f"{n}_knowledge_suite_ids.sql"))


def test_a_live_clickhouse_only_build_refuses_the_boot(boot: _Boot) -> None:
    boot.below = [(1000, True)]
    with pytest.raises(suites_boot.ClickHouseOnlyBuildLive):
        boot.run()
    assert "close" not in boot.log and boot.starts == []


def test_the_boot_waits_out_the_last_send_and_checks_again(boot: _Boot) -> None:
    # stopped 20 s ago: the live window (30 s) and a send's bound (60 s) are not past
    boot.below = [(20_000, False), (90_000, False)]
    boot.run()
    assert boot.log[:3] == ["read below", "sleep 70", "read below"]
    assert boot.log[-1] == "close"


def test_a_build_that_returns_during_the_wait_refuses_the_boot(boot: _Boot) -> None:
    boot.below = [(20_000, False), (1000, True)]
    with pytest.raises(suites_boot.ClickHouseOnlyBuildLive):
        boot.run()


def test_with_no_marker_every_row_is_copied_under_the_lock(boot: _Boot) -> None:
    boot.namespaces = [("o", "a")]
    boot.rows = {"loom.knowledge_suites": [{"suite": "s", "revision": 1}]}
    assert boot.run() == 1
    assert boot.starts == [None, None]
    i = boot.log.index("read loom.knowledge_suites a")
    assert boot.log[i - 1] == "lock shared" and boot.log[i + 1] == "copy loom.suite_revisions 1"
    assert boot.log[-1] == "close"


def test_with_a_marker_the_tail_since_the_margin_is_copied(boot: _Boot) -> None:
    boot.marker = NOW - timedelta(days=1)
    boot.run()
    assert boot.starts[0] == boot.marker - timedelta(seconds=pg_suites.BACKFILL_MARGIN_S)


def test_the_boot_moves_the_marker_and_keeps_an_earlier_boots_mark(boot: _Boot) -> None:
    boot.run()
    sql, args = boot.closed
    assert args == (NOW,)  # the Postgres clock read before the copy
    assert "copied_through = greatest(loom.suites_backfill.copied_through, $1)" in sql
    assert "pg_only_since = coalesce(loom.suites_backfill.pg_only_since, clock_timestamp())" in sql


def test_a_fresh_stack_copies_nothing_and_starts(boot: _Boot) -> None:
    assert boot.run() == 0 and boot.log == ["read below", "close"]


@pytest.mark.parametrize("code", [60, 81])
def test_a_dropped_clickhouse_suite_table_copies_nothing(boot: _Boot, code: int) -> None:
    boot.ch_error = RuntimeError(f"Code: {code}. DB::Exception: Table does not exist")
    assert boot.run() == 0 and boot.log[-1] == "close"


def test_any_other_clickhouse_error_fails_the_boot(boot: _Boot) -> None:
    boot.ch_error = RuntimeError("Code: 159. DB::Exception: Timeout exceeded")
    with pytest.raises(RuntimeError, match="Code: 159"):
        boot.run()
    assert "close" not in boot.log


def test_the_clickhouse_authority_copies_nothing(
    boot: _Boot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert boot.run() == 0 and boot.log == []

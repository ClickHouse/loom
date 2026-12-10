"""The 'unmarked' hint rows of the Postgres refusal table: a literal longer than ANCHOR
stored without its 'anchored' mark gets one, written by the table's Postgres writer, and
nothing else does."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain import refusals as domain
from server.memory.store import refusals

ROOT = Path(__file__).resolve().parents[2]
BACKFILL = ROOT / "schemas" / "pg_migrations" / "031_memory_refusals_unmarked.sql"


class _Conn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    async def executemany(self, sql: str, rows: Any) -> None:
        self.calls.append(("executemany", sql, list(rows)))

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql, args))
        return "INSERT 0 0"


def _row(kind: str, units: int, digest: str = "d" * 64, **over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s",
        "scope_kind": "identity",
        "scope_value": "ns",
        "actor": "user:u1",
        "source_class": "imported",
        "kind": kind,
        "units": units,
        "digest": digest,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        **over,
    }


def _insert(rows: list[dict[str, Any]]) -> list[tuple[str, str, Any]]:
    conn = _Conn()
    asyncio.run(refusals.insert_postgres(conn, rows))
    return conn.calls


def test_a_long_literal_without_its_mark_gets_a_hint() -> None:
    long = domain.ANCHOR + 4
    batch = [_row("value", 0, "v" * 64), _row("literal", long), _row("literal", 3, "s" * 64)]
    calls = _insert(batch)
    assert [c[0] for c in calls] == ["executemany", "execute"]
    sql, args = calls[1][1], calls[1][2]
    assert sql == refusals._UNMARKED
    assert "INSERT INTO loom.memory_refusals" in sql
    assert "'unmarked'" in sql
    assert "NOT EXISTS" in sql and "'anchored'" in sql
    assert sql.rstrip().endswith("ON CONFLICT DO NOTHING")
    bound = dict(zip(refusals._HINT_COLUMNS, args, strict=True))
    literal = batch[1]
    assert bound == {c: [literal[c]] for c in refusals._HINT_COLUMNS}


def test_a_marked_or_short_literal_gets_no_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    long = domain.ANCHOR + 4
    marked = [_row("anchored", long), _row("anchor", long, "a" * 64), _row("literal", long)]
    short = [_row("literal", domain.ANCHOR)]
    for batch in (marked, short):
        assert [c[0] for c in _insert(batch)] == ["executemany"]

    conn = _Conn()
    monkeypatch.setattr(refusals, "_writer", lambda: "user:u1")
    text = " ".join(f"word{i}" for i in range(domain.ANCHOR + 4))
    row = {"org": "o", "namespace": "ns", "user_id": "u1", "value": text}
    asyncio.run(refusals.record_postgres(conn, [row]))
    assert [c[0] for c in conn.calls] == ["executemany"]
    kinds = {r[9] for r in conn.calls[0][2]}
    assert {"literal", "anchored", "anchor"} <= kinds


def test_a_hint_takes_the_literal_of_another_scope_apart() -> None:
    long = domain.ANCHOR + 1
    # The mark of the same digest under another user leaves this user's literal unmarked.
    batch = [_row("anchored", long, user_id="u2"), _row("literal", long)]
    calls = _insert(batch)
    assert [c[0] for c in calls] == ["executemany", "execute"]
    assert calls[1][2][refusals._HINT_COLUMNS.index("user_id")] == ["u1"]


def test_an_empty_batch_sends_nothing() -> None:
    assert _insert([]) == []


# A Postgres writer of the table: the ClickHouse insert names the table without INSERT INTO.
_WRITER = re.compile(r"INSERT\s+INTO\s+loom\.memory_refusals\b")


def test_insert_postgres_is_the_one_postgres_writer_of_memory_refusals() -> None:
    writers = sorted(
        str(p.relative_to(ROOT))
        for p in (ROOT / "server").rglob("*.py")
        if _WRITER.search(text := p.read_text()) and "refusals.hint_unmarked(" not in text
    )
    # Another writer leaves long literals without the hint a check reads their lengths
    # through: it goes through insert_postgres, or calls hint_unmarked in its transaction.
    assert writers == ["server/memory/store/refusals.py"]


def test_the_hint_backfill_uses_the_anchor_constant() -> None:
    sql = BACKFILL.read_text()
    assert domain.ANCHOR == 8
    assert re.search(r"\bunits > 8\b", sql)
    assert "'unmarked'" in sql and "'anchored'" in sql
    assert "ON CONFLICT DO NOTHING" in sql


def test_the_export_leaves_out_hint_rows() -> None:
    source = (ROOT / "server" / "cli" / "instance_export.py").read_text()
    pg_read = source[source.index('with w.section("memory_refusals")') :]
    pg_read = pg_read[: pg_read.index("continue")]
    assert "kind <> 'unmarked'" in pg_read

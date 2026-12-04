"""loom.knowledge_reports statements: a change reads the report head with sequential
consistency and writes the next version synchronously, so a writer on another replica
never checks its expected version against a stale head."""

from __future__ import annotations

import asyncio
from typing import Any

from server.knowledge.store import reports as reports_store


class _CH:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.insert_settings: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sql.append(sql)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append(sql)
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.insert_settings.append(kw.get("settings") or {})


def test_head_reads_are_sequential_and_writes_synchronous() -> None:
    ch = _CH()
    asyncio.run(reports_store.latest("o", "ns", "r1", ch=ch))
    asyncio.run(reports_store.latest_many("o", "ns", ["r1", "r2"], ch=ch))
    assert len(ch.sql) == 2
    assert all(s.endswith("SETTINGS select_sequential_consistency = 1") for s in ch.sql)
    row = dict.fromkeys(reports_store.COLUMNS, "")
    asyncio.run(reports_store.insert_version(row, ch=ch))
    assert ch.insert_settings == [{"async_insert": 0, "wait_for_async_insert": 1}]


def test_the_queue_reads_every_acknowledged_change() -> None:
    """A replica behind a take or a resolve would list the old state, or leave out a report
    another replica acknowledged."""
    ch = _CH()
    asyncio.run(
        reports_store.list_reports(
            "o",
            "ns",
            states=["taken"],
            kinds=[],
            target_kind="",
            target_key="",
            assignee="",
            reporter="",
            limit=50,
            ch=ch,
        )
    )
    [sql] = ch.sql
    assert sql.endswith("SETTINGS select_sequential_consistency = 1")


def test_the_copies_at_an_address_are_read_from_every_acknowledged_live_report() -> None:
    """The address filter keeps only these copies: a replica that missed a report would
    drop it from a page the list query on another replica finds it for."""
    ch = _CH()
    asyncio.run(reports_store.copies_at("o", "ns", "gdrive:plan", ch=ch))
    [sql] = ch.sql
    assert f"FROM {reports_store.TABLE} FINAL" in sql and "AND NOT deleted" in sql
    assert sql.endswith("SETTINGS select_sequential_consistency = 1")

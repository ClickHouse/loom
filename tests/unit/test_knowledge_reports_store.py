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


def _selected(sql: str) -> list[str]:
    return [c.strip("`") for c in sql.split(" FROM ", 1)[0].removeprefix("SELECT ").split(", ")]


def test_the_queue_reads_no_search_reference() -> None:
    """The queue serves no part of a report's search reference, the widest column a report
    holds: a page that selected it would read it for every report of the namespace before
    the limit. A read of one report still returns it."""
    assert _selected(_list_statement()) == [c for c in reports_store.COLUMNS if c != "search"]
    ch = _CH()
    asyncio.run(reports_store.latest("o", "ns", "r1", ch=ch))
    asyncio.run(reports_store.latest_many("o", "ns", ["r1"], ch=ch))
    assert [_selected(sql) for sql in ch.sql] == [list(reports_store.COLUMNS)] * 2


def test_the_copies_at_an_address_are_read_from_every_acknowledged_report() -> None:
    """The address filter keeps only these copies: a replica that missed a report would
    drop it from a page the list query on another replica finds it for."""
    ch = _CH()
    asyncio.run(reports_store.copies_at("o", "ns", "gdrive:plan", ch=ch))
    [sql] = ch.sql
    assert f"FROM {reports_store.TABLE} FINAL" in sql
    assert sql.endswith("SETTINGS select_sequential_consistency = 1")


def _list_statement(**kw: Any) -> str:
    ch = _CH()
    asyncio.run(
        reports_store.list_reports(
            "o",
            "ns",
            states=["open"],
            kinds=[],
            target_kind="",
            target_key="",
            assignee="",
            reporter="",
            limit=50,
            ch=ch,
            **kw,
        )
    )
    [sql] = ch.sql
    return sql


def test_oldest_first_orders_by_filing_time() -> None:
    """Fails when the default order changed, or when the flag orders by the last change:
    a report taken long ago would fall behind one filed today."""
    newest_change = _list_statement()
    assert " ORDER BY updated_at DESC, report_id LIMIT {limit:UInt32}" in newest_change
    oldest = _list_statement(oldest_first=True)
    assert " ORDER BY created_at ASC, report_id LIMIT {limit:UInt32}" in oldest
    assert "updated_at" not in oldest.split(" ORDER BY ", 1)[1]
    # Nothing else of the statement differs.
    assert oldest.replace("created_at ASC", "updated_at DESC") == newest_change
    for sql in (newest_change, oldest):
        assert f"FROM {reports_store.TABLE} FINAL" in sql
        assert "WHERE org = {org:String} AND namespace = {ns:String}" in sql
        assert sql.endswith("SETTINGS select_sequential_consistency = 1")

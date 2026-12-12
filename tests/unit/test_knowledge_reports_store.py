"""loom.knowledge_reports statements: a change reads the report head with sequential
consistency and writes the next version synchronously, so a writer on another replica
never checks its expected version against a stale head. The read of the open
missing-knowledge reports runs on clickhouse-local."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import pytest

from server.knowledge.store import reports as reports_store
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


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


def _filed(namespace: str, n: int, **over: Any) -> str:
    """One report row as a VALUES tuple: `missing`, `open`, no target, filed on minute `n`."""
    row = {"org": "o", "kind": "missing", "state": "open", "target_kind": "", **over}
    return (
        f"('{row['org']}', '{namespace}', 'r{n:03d}', 1, '{row['kind']}', '{row['state']}', "
        f"'{row['target_kind']}', 'problem {n}', toDateTime64('2030-01-01 00:00:00', 3) + {n * 60})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_missing_report_window_rotates_by_day_in_one_namespace(tmp_path: Any) -> None:
    """Fails when the window is the oldest reports alone, so reports behind ten no
    document answers are never read; when the day is read inside the statement, so two
    reads of one day differ or a test cannot fix it; or when a predicate of the range is
    dropped, so a report of another org, namespace, kind or state, or one with a target,
    is read as a question."""
    mine = [_filed("ns", n) for n in range(30)]
    others = [
        _filed("other", 100),
        _filed("ns", 101, org="p"),
        _filed("ns", 102, kind="incorrect"),
        _filed("ns", 103, kind="outdated"),
        _filed("ns", 104, target_kind="memory"),
        _filed("ns", 105, state="needs_evidence"),
        _filed("ns", 106, state="resolved"),
        _filed("ns", 107, state="dismissed"),
    ]
    run(
        [
            ddl("knowledge_reports"),
            "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, "
            "state, target_kind, problem, created_at) VALUES " + ", ".join(mine + others),
            # A report taken since it was filed is read at its latest version.
            "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, "
            "state, target_kind, problem, created_at) VALUES "
            + _filed("ns", 0).replace(", 1, 'missing', 'open'", ", 2, 'missing', 'taken'")
            + ", "
            + _filed("ns", 1).replace(", 1, 'missing', 'open'", ", 2, 'missing', 'resolved'"),
        ],
        "SELECT 1",
        path=tmp_path,
    )

    class _Kept(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            self.sql.append(sql)
            return run([], sql, params, path=tmp_path)

    ch = _Kept()

    def window(day: date) -> list[str]:
        rows = asyncio.run(reports_store.open_missing("o", "ns", day, 10, ch=ch))
        assert [set(r) for r in rows] == [{"report_id", "problem", "created_at"}] * len(rows)
        return [str(r["report_id"]) for r in rows]

    first, second = window(date(2030, 3, 1)), window(date(2030, 3, 2))
    eligible = {f"r{n:03d}" for n in range(30)} - {"r001"}
    for read in (first, second):
        assert len(read) == 10 and set(read) <= eligible
        # Oldest filed first: the ids are numbered in filing order.
        assert read == sorted(read)
    # Two days give two windows, and neither is the ten oldest.
    assert set(first) != set(second)
    oldest = sorted(eligible)[:10]
    assert first != oldest and second != oldest
    # The day is bound: the same day reads the same reports.
    assert window(date(2030, 3, 1)) == first
    for sql in ch.sql:
        assert "{day:Date}" in sql and "today()" not in sql and "now()" not in sql
        assert sql.endswith("SETTINGS select_sequential_consistency = 1")
    # Another namespace reads its own report and none of these.
    other = asyncio.run(reports_store.open_missing("o", "other", date(2030, 3, 1), 10, ch=ch))
    assert [(r["report_id"], r["problem"]) for r in other] == [("r100", "problem 100")]

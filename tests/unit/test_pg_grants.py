"""The grants' Postgres head (`server.core.pg_grants`): its schema against the ClickHouse
table it replaces, the values a writer may store, the copy's sanitizing, the statements it
writes, and the ClickHouse-only paths, which send what they always sent."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg, pg_grants
from server.core.errors import ValidationError

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "schemas" / "pg_migrations" / "069_namespace_grants.sql"


def _clickhouse_columns() -> list[tuple[str, str]]:
    text = (ROOT / "schemas" / "schema.sql").read_text()
    head = "CREATE TABLE IF NOT EXISTS loom.namespace_grants\n(\n"
    body = text.split(head, 1)[1].split("\n)", 1)[0]
    out = []
    for line in body.splitlines():
        m = re.match(r"\s*`(\w+)` (.+?)(?: DEFAULT .*)?,?$", line)
        assert m, line
        out.append((m.group(1), m.group(2).rstrip(",")))
    return out


def _postgres_columns() -> list[str]:
    body = MIGRATION.read_text().split("CREATE TABLE IF NOT EXISTS loom.namespace_grants (", 1)
    lines = body[1].split("\n)", 1)[0].splitlines()
    names = [re.match(r" {4}(\w+) ", line) for line in lines]
    return [m.group(1) for m in names if m and m.group(1) != "PRIMARY"]


def test_the_head_has_the_clickhouse_columns_in_its_order() -> None:
    clickhouse = _clickhouse_columns()
    assert [c for c, _ in clickhouse] == _postgres_columns()
    assert clickhouse == list(pg_grants.COLUMNS)


def test_the_head_is_keyed_and_indexed_as_its_readers_read_it() -> None:
    sql = MIGRATION.read_text()
    assert "PRIMARY KEY (org, namespace, subject)" in sql
    assert "ON loom.namespace_grants (lower(subject), org)" in sql
    assert "ON loom.namespace_grants (org, granted_by)" in sql
    assert "ON loom.namespaces (owner_email) WHERE active" in sql


def _row(**over: Any) -> dict[str, Any]:
    return {"org": "acme", "namespace": "ns", "subject": "a@x.io", **over}


def test_a_writer_row_takes_the_clickhouse_defaults_in_whole_seconds() -> None:
    at = datetime(2030, 1, 2, 3, 4, 5, 678_901)
    values = pg_grants.head_values(_row(role="writer", granted_at=at, version=7))
    assert "version" not in values
    assert values["granted_at"] == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert values["status"] == "active"
    assert values["granted_by"] == ""
    assert values["revoked_at"] is None and values["pending_role"] is None
    assert pg_grants.as_row(values)["granted_at"] == datetime(2030, 1, 2, 3, 4, 5)


def test_a_writer_row_refuses_what_postgres_cannot_hold() -> None:
    for row in (
        _row(subject="a\x00@x.io"),
        _row(granted_by="\ud800"),
        _row(no_such_column=1),
        {"org": "acme", "namespace": "ns"},
    ):
        with pytest.raises(ValidationError):
            pg_grants.head_values(row)


def test_a_write_replaces_the_row_whole_and_postgres_sets_its_version() -> None:
    sql = pg_grants._UPSERT
    assert "ON CONFLICT (org, namespace, subject) DO UPDATE SET" in sql
    assert "pending_role = EXCLUDED.pending_role" in sql  # a column left out takes its default
    assert "subject = EXCLUDED" not in sql
    assert sql.endswith("version = GREATEST(g.version + 1, EXCLUDED.version)")


async def test_a_read_naming_text_postgres_cannot_store_matches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(*args: Any) -> Any:
        raise AssertionError("sent to Postgres")

    monkeypatch.setattr(pg, "fetch", refused)
    monkeypatch.setattr(pg, "fetchval", refused)
    assert await pg_grants.rows("SELECT 1 WHERE $1 = $1", "a\x00") == []
    assert await pg_grants.exists("subject = $1", "\ud800") is False
    assert await pg_grants.count("subject = $1", "a\x00") == 0
    assert await pg_grants.granted_namespaces("acme", ["a\x00"]) == []


class _Conn:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, ...]] = []

    async def fetchval(self, sql: str, *args: Any) -> str:
        self.sent.append(args)
        return str(args[2])


async def test_the_copy_keeps_revoked_rows_and_their_versions_and_skips_what_it_cannot_store(
    caplog: pytest.LogCaptureFixture,
) -> None:
    revoked = _row(role="viewer", revoked_at=datetime(2030, 1, 1), version=5, granted_by="b")
    found = [revoked, _row(subject="c\x00@x.io", version=6), _row(subject="d", granted_by="\x00")]
    conn = _Conn()
    with caplog.at_level(logging.WARNING):
        assert await pg_grants._copy_page(conn, found) == 2
    first, second = conn.sent
    assert first[-1] == 5  # the source's version
    assert first[pg_grants._WRITTEN.index("revoked_at")] == datetime(2030, 1, 1, tzinfo=UTC)
    assert second[pg_grants._WRITTEN.index("granted_by")] == ""
    assert "skips acme/ns/c" in caplog.text
    assert "no issuer" in caplog.text


async def test_the_copy_refuses_a_version_postgres_cannot_hold() -> None:
    with pytest.raises(ValidationError, match="version"):
        await pg_grants._copy_page(_Conn(), [_row(version=2**63)])


class _CH:
    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.sent: list[str] = []

        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append(sql)
        self.params.append(params)
        return self.pages.pop(0) if self.pages else []

    async def execute(self, sql: str) -> None:
        self.sent.append(sql)


async def test_the_copy_pages_in_key_order_and_then_empties_clickhouse() -> None:
    # The page ends on a row the copy skips: its key still goes in the cursor, which jsonb
    # stores, and the next page reads past it.
    ch = _CH([[_row(subject="a"), _row(subject="b\x00")]])
    step = pg_grants.copy_step(ch)
    first = await step.page(None)
    assert isinstance(first.last, str) and "\x00" not in first.last
    assert (await step.page(first.last)).insert is None
    assert ch.params[-1]["sub"] == "b\x00"
    await step.clear()
    assert ch.sent[-1] == pg_grants.EMPTY_CLICKHOUSE


# -- ClickHouse-only: what it sends, as ever ---------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.reads: list[str] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.inserts.append((table, rows))

    async def query_one(self, sql: str, params: dict[str, Any]) -> None:
        self.reads.append(sql)


async def test_clickhouse_only_writes_and_reads_grants_in_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import grant_cache
    from server.identity.store import grants, namespace_census

    async def refused(*args: Any, **kw: Any) -> Any:
        raise AssertionError("a Postgres write under ClickHouse-only")

    async def changed(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_grants, "write", refused)
    monkeypatch.setattr(grant_cache, "changed", changed)
    ch = _Recorder()
    await grants.insert_rows([_row(role="viewer")], ch=ch)  # type: ignore[arg-type]
    assert ch.inserts == [("loom.namespace_grants", [_row(role="viewer")])]
    await namespace_census.in_use("acme", "ns", [], ch=ch)  # type: ignore[arg-type]
    assert "loom.namespace_grants FINAL" in ch.reads[0]


async def test_postgres_reads_the_live_grant_leg_of_in_use_from_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.store import steps_pg
    from server.identity.store import namespace_census

    sent: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> None:
        sent.append(sql)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    await steps_pg.pg_holds_namespace("acme", "ns")
    await steps_pg.pg_holds_org("acme")
    assert "FROM loom.namespace_grants WHERE org = $1 AND namespace = $2 AND revoked_at" in sent[0]
    assert "FROM loom.namespace_grants WHERE org = $1 LIMIT 1" in sent[1]
    ch = _Recorder()
    await namespace_census.in_use("acme", "ns", [], ch=ch)  # type: ignore[arg-type]
    assert "namespace_grants" not in ch.reads[0]


@pytest.mark.parametrize("store, emptied", [("clickhouse", True), ("postgres", False)])
async def test_a_reconcile_empties_clickhouse_grants_only_after_a_clickhouse_restore(
    monkeypatch: pytest.MonkeyPatch, store: str, emptied: bool
) -> None:
    from server.cli import restore
    from server.core import mode_steps

    ran: list[str] = []

    async def run_once(name: str, step: Any) -> None:
        ran.append(name)

    async def empty(ch: Any) -> None:
        ran.append("emptied")

    monkeypatch.setattr(mode_steps, "run_once", run_once)
    monkeypatch.setattr(pg_grants, "empty_clickhouse", empty)
    await restore._grants_head(_CH([]), store, [])  # type: ignore[arg-type]
    assert ran == ["head_copied:namespace_grants", *(["emptied"] if emptied else [])]

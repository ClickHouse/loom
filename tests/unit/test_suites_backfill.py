"""The suites backfill copies the suite rows a ClickHouse-only build wrote into Postgres,
a page at a time under the namespace's suite lock, from the marker less its margin (every
row before the first walk ended), and a pass goes on from the last namespace the walk
copied; `loom erasure-re-verify` deletes the Postgres suite rows an erasure by
such a build left without a ClickHouse twin, and refuses once a Postgres-only build has
booted (docs/architecture/rolling-upgrades.md, rule 161)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import hygiene
from server.core import pg
from server.knowledge.store import pg_suites, suite_copies
from server.knowledge.workers import suites_backfill

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DRAFT = {
    "org": "o",
    "namespace": "ns",
    "suite": "billing",
    "case_id": "draft-0123456789ab",
    "content": '{"kind":"expect"}',
    "drafted_by": "agent:a",
    "drafted_at": datetime(2026, 11, 30, 9, 0, 0),
}


class _CH:
    """ClickHouse's suite tables as the backfill reads them: `answer(sql, params)`."""

    def __init__(self) -> None:
        self.answer: Any = None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self.answer(sql, params or {})


class _Conn:
    """Postgres: the marker row, its walk, and the ids each suite table holds."""

    def __init__(self, log: list[str], marker: tuple[Any, Any] = (None, None)) -> None:
        self.log = log
        self.marker = marker
        self.walk: tuple[Any, str, str] = (None, "", "")
        self.ids: dict[str, set[uuid.UUID]] = {}

    async def execute(self, sql: str, *args: Any, **_: Any) -> str:
        if "pg_advisory_xact_lock_shared" in sql:
            self.log.append("lock shared")
        elif "pg_advisory_xact_lock" in sql:
            self.log.append("lock")
        elif sql.startswith("UPDATE loom.suites_backfill SET walk_org"):
            assert args[0] == self.walk[0]
            self.walk = (args[0], args[1], args[2])
            self.log.append(f"walked {args[1]}/{args[2]}")
        elif sql.startswith("UPDATE loom.suites_backfill SET copied_through"):
            assert args[0] == self.walk[0]
            self.marker = (args[0], self.marker[1])
            self.walk = (None, "", "")
            self.log.append(f"marker {args[0].isoformat()}")
        elif sql.startswith("DELETE FROM loom.suite"):
            self.log.append(f"delete {sql.split()[2]} {sorted(args[2])}")
            return f"DELETE {len(args[2])}"
        return "OK"

    async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
        if "hashtextextended" in sql:
            return [{"k": 1}]
        if sql.startswith("SELECT id FROM"):
            table = sql.split()[3]
            return [{"id": i} for i in args[2] if i in self.ids.get(table, set())]
        if sql.startswith("SELECT id::text"):
            table = sql.split(" FROM ")[1].split()[0]
            return [{"id": str(i)} for i in self.ids.get(table, set())]
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert "suites_backfill" in sql
        through, since = self.marker
        if sql.startswith("INSERT"):
            self.log.append("open walk")
            if self.walk[0] is None:
                self.walk = (NOW, "", "")
            started, org, ns = self.walk
            return {
                "copied_through": through,
                "walk_started": started,
                "walk_org": org,
                "walk_namespace": ns,
            }
        self.log.append("read marker")
        return None if through is None else {"copied_through": through, "pg_only_since": since}

    async def executemany(self, sql: str, rows: list[list[Any]]) -> None:
        table = sql.split()[2]
        for row in rows:
            self.ids.setdefault(table, set()).add(row[-2])
        self.log.append(f"copy {table} {len(rows)}")

    def transaction(self) -> Any:
        log = self.log

        class _Tx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, kind: Any, *_: Any) -> None:
                log.append("rollback" if kind else "commit")

        return _Tx()


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> tuple[_Conn, _CH]:
    log: list[str] = []
    conn = _Conn(log)

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        yield conn
        log.append("commit")

    @asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[Any]:
        yield conn

    ch = _CH()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(suite_copies, "_default_client", lambda: ch)
    return conn, ch


def _answer_tail(
    ch: _CH, log: list[str], rows: list[dict[str, Any]], namespaces: tuple[str, ...] = ("ns",)
) -> None:
    """The ClickHouse side: each of `namespaces` holds `rows` (drafts) of N-1."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT DISTINCT org, namespace" in sql:
            log.append(f"walk from {params.get('start')} after {params['ns']!r}")
            return [{"org": "o", "namespace": n} for n in namespaces if n > params["ns"]]
        assert "id = ''" in sql, sql
        log.append(f"read {sql.split(' FROM ')[1].split()[0]}")
        found = rows if "knowledge_suite_drafts" in sql else []
        return [{**r, "namespace": params["ns"]} for r in found]

    ch.answer = answer


def test_a_pass_with_no_marker_copies_every_row_and_sets_the_marker(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ch = stores
    _answer_tail(ch, conn.log, [DRAFT])
    assert asyncio.run(suites_backfill.copy_pass()) == 1
    # the walk starts at the clock before the first ClickHouse read; a shared lock
    # before each read
    assert conn.log[0] == "open walk"
    assert conn.log.index("lock shared") < conn.log.index("read loom.knowledge_suites")
    assert "lock" not in conn.log
    assert "walk from None after ''" in conn.log
    assert conn.log[-2:] == [f"marker {NOW.isoformat()}", "commit"]
    # a second pass inserts nothing: the copy's id is derived from its columns
    conn.log.clear()
    _answer_tail(ch, conn.log, [DRAFT])
    assert asyncio.run(suites_backfill.copy_pass()) == 0


def test_a_pass_with_a_marker_starts_its_margin_before_it(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ch = stores
    conn.marker = (NOW - timedelta(minutes=5), None)
    _answer_tail(ch, conn.log, [])
    asyncio.run(suites_backfill.copy_pass())
    start = (NOW - timedelta(minutes=5) - timedelta(seconds=3600)).replace(tzinfo=None)
    assert f"walk from {start} after ''" in conn.log


def test_a_pass_cut_short_goes_on_from_the_last_namespace_copied(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ch = stores
    _answer_tail(ch, conn.log, [DRAFT], namespaces=("a", "b", "c"))
    real = suites_backfill.copy_namespace

    async def cut_at_b(org: str, namespace: str, start: Any) -> int:
        if namespace == "b":
            raise TimeoutError("the pass's deadline")
        return await real(org, namespace, start)

    monkeypatch.setattr(suites_backfill, "copy_namespace", cut_at_b)
    with pytest.raises(TimeoutError):
        asyncio.run(suites_backfill.copy_pass())
    assert conn.walk == (NOW, "o", "a") and conn.marker == (None, None)
    monkeypatch.setattr(suites_backfill, "copy_namespace", real)
    conn.log.clear()
    assert asyncio.run(suites_backfill.copy_pass()) == 2  # b and c
    assert conn.log[:3] == ["open walk", "commit", "walk from None after 'a'"]
    # the marker is the walk's start, not the second pass's
    assert conn.marker[0] == NOW and conn.walk == (None, "", "")


def test_a_namespace_is_copied_a_page_at_a_time(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ch = stores
    table = "loom.knowledge_suite_drafts"
    monkeypatch.setitem(
        suite_copies.TABLES, table, suite_copies.TABLES[table]._replace(page_rows=2)
    )
    drafts = [{**DRAFT, "case_id": f"draft-{i:012x}"} for i in range(5)]
    afters: list[Any] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if table not in sql:
            return []
        assert "LIMIT 2 WITH TIES" in sql
        after = params.get("k1")
        afters.append(after)
        return [d for d in drafts if after is None or d["case_id"] > after][:2]

    ch.answer = answer
    assert asyncio.run(suites_backfill.copy_namespace("o", "ns", None)) == 5
    assert afters == [None, "draft-000000000001", "draft-000000000003"]
    # one transaction and one shared lock a page
    assert conn.log.count("lock shared") == 3 + 2  # and one page of each other table


def test_the_worker_is_idle_under_the_clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    tags: list[str] = []
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(suites_backfill, "set_query_tag", tags.append)
    assert asyncio.run(suites_backfill.run_pass()) == 0
    assert tags == ["worker.suites_backfill"]


def test_a_derived_id_is_the_same_for_the_same_row_from_either_clock() -> None:
    aware = {**DRAFT, "drafted_at": DRAFT["drafted_at"].replace(tzinfo=UTC)}
    table = "loom.knowledge_suite_drafts"
    assert suite_copies.derived_id(table, DRAFT) == suite_copies.derived_id(table, aware)
    assert suite_copies.derived_id(table, DRAFT) != suite_copies.derived_id(
        table, {**DRAFT, "content": ""}
    )


# --- erasure-re-verify ----------------------------------------------------------------


def test_re_verify_deletes_postgres_rows_without_a_twin(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = stores
    copied = uuid.UUID(suite_copies.derived_id("loom.knowledge_suite_drafts", DRAFT))
    mine, orphan = uuid.uuid4(), uuid.uuid4()
    conn.ids["loom.suite_drafts"] = {copied, mine, orphan}

    async def twins(table: str, org: str, ns: str, **_: Any) -> set[str]:
        # ClickHouse still holds the copied N-1 row (no id) and N's row with its id
        return {str(copied), str(mine)} if table == "loom.knowledge_suite_drafts" else set()

    monkeypatch.setattr(suite_copies, "twin_ids", twins)
    assert asyncio.run(hygiene._suite_rows_left(None, "o", "ns", resume=False)) == 1
    assert asyncio.run(hygiene._suite_rows_left(None, "o", ["ns"], resume=True)) == 0
    assert f"delete loom.suite_drafts {[str(orphan)]}" in conn.log
    # exclusive, so no write of the namespace commits while it reads the twins
    assert conn.log.index("lock") < conn.log.index("read marker")


def test_re_verify_refuses_once_a_postgres_only_build_booted(
    stores: tuple[_Conn, _CH], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _ = stores
    conn.marker = (NOW, NOW)
    conn.ids["loom.suite_drafts"] = {uuid.uuid4()}

    async def twins(*a: Any, **k: Any) -> set[str]:
        raise AssertionError("no twin is read once refused")

    monkeypatch.setattr(suite_copies, "twin_ids", twins)
    assert asyncio.run(hygiene._suite_rows_left(None, "o", "ns", resume=True)) == 1
    assert not any(line.startswith("delete") for line in conn.log)
    # the marker is read under the lock, so a boot racing the step is seen
    assert conn.log.index("lock") < conn.log.index("read marker")


def test_a_copy_skips_ids_the_namespace_holds(stores: tuple[_Conn, _CH]) -> None:
    conn, _ = stores
    row = {**DRAFT, "id": suite_copies.derived_id("loom.knowledge_suite_drafts", DRAFT)}
    assert asyncio.run(pg_suites.copy(conn, "loom.suite_drafts", "o", "ns", [row])) == 1
    assert asyncio.run(pg_suites.copy(conn, "loom.suite_drafts", "o", "ns", [row])) == 0


def test_the_boundary_is_cut_to_the_millisecond_both_stores_compare() -> None:
    class _Marker:
        async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
            return [{"copied_through": datetime(2026, 12, 1, 12, 0, 0, 123_789, tzinfo=UTC)}]

    edge = asyncio.run(pg_suites.boundary(_Marker()))
    assert edge == datetime(2026, 12, 1, 11, 0, 0, 123_000, tzinfo=UTC)

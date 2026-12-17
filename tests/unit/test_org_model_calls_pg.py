"""The org model-call switch under the Postgres authority (`server.core.pg_model_calls`): a
change upserts the org's row with a version Postgres sets, the reads are Postgres reads,
the extraction queue's drop pass binds the orgs long switched off in place of its ClickHouse
subquery, and the upgrade's copy takes ClickHouse's rows once, leaving out the orgs deleting
or deleted. ClickHouse-only sends what it always sent, with no Postgres statement."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import pg, pg_model_calls
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.identity.api.models_model_calls import OrgModelCallsInput, OrgSetModelCallsInput
from server.identity.app import model_calls
from server.identity.store import model_calls as repo
from server.llm import customer
from server.memory.app import extraction_queue as q
from tests.unit.switch_state import switch_unread

ROOT = Path(__file__).resolve().parents[2]
_RETIRED_SQL = "FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


class _Postgres:
    """loom.org_model_calls and the org states, with every statement logged in order."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.org_states: dict[str, str] = {}
        self.log: list[Any] = []
        self.clock = 10**18

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_model_calls._UPSERT
        org, enabled, reason, by, at, locked, locked_by = args
        self.log.append(("upsert", org))
        self.clock += 1
        old = self.rows.get(org, {"version": 0})["version"]
        self.rows[org] = {
            "enabled": enabled,
            "reason": reason,
            "updated_by": by,
            "updated_at": at,
            "locked": locked,
            "locked_by": locked_by,
            "version": max(old + 1, self.clock),
        }
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == pg_model_calls._ROW:
            self.log.append(("row", args[0]))
            found = self.rows.get(args[0])
            return [] if found is None else [{k: found[k] for k in found if k != "version"}]
        if sql == pg_model_calls._OFF:
            self.log.append("off")
            return [{"org": o} for o, r in sorted(self.rows.items()) if not r["enabled"]]
        if sql == pg_model_calls._LONG_OFF:
            self.log.append(("long_off", args[0]))
            # Every org off is off long enough here.
            return [{"org": o} for o, r in sorted(self.rows.items()) if not r["enabled"]]
        assert _RETIRED_SQL in sql, sql
        self.log.append(("retired", args[0]))
        return [{"org": o} for o in args[0] if self.org_states.get(o) in args[1]]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self)
        yield conn
        self.log.append(conn.sent)


class _Conn:
    def __init__(self, db: _Postgres) -> None:
        self.db = db
        self.sent: list[tuple[str, str]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_model_calls._COPY
        added = 0
        for org, enabled, reason, by, at, locked, locked_by, version in zip(*args, strict=True):
            self.sent.append(("copy", org))
            if org not in self.db.rows:
                self.db.rows[org] = {
                    "enabled": enabled,
                    "reason": reason,
                    "updated_by": by,
                    "updated_at": at,
                    "locked": locked,
                    "locked_by": locked_by,
                    "version": version,
                }
                added += 1
        return f"INSERT 0 {added}"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Postgres]:
    from server.auth import grant_claims

    @asynccontextmanager
    async def held(org: str) -> AsyncIterator[None]:
        yield

    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "execute", db.execute)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(grant_claims, "model_calls_change", held)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Refusing())
    switch_unread()
    yield db
    switch_unread()


async def test_a_change_upserts_the_orgs_row_and_reads_it_back_from_postgres(
    db: _Postgres,
) -> None:
    out = await model_calls.handle_org_set_model_calls(
        OrgSetModelCallsInput(org="acme", enabled=False, reason="AI off")
    )
    assert db.log == [("row", "acme"), ("upsert", "acme")]
    stored = db.rows["acme"]
    assert stored["enabled"] is False and stored["locked"] is False
    assert (stored["reason"], stored["updated_by"], stored["locked_by"]) == ("AI off", "admin", "")
    assert stored["updated_at"].tzinfo is UTC and stored["version"] > 10**18
    read = await model_calls.handle_org_model_calls(OrgModelCallsInput(org="acme"))
    assert read == out
    assert (read.enabled, read.reason, read.updated_by, read.locked) == (
        False,
        "AI off",
        "admin",
        False,
    )

    # Still off: the time it was switched off stays, and the version climbs.
    first = stored["version"]
    again = await model_calls.handle_org_set_model_calls(
        OrgSetModelCallsInput(org="acme", enabled=False, reason="still off", locked=True)
    )
    assert again.updated_at == out.updated_at and again.locked is True
    assert db.rows["acme"]["version"] > first

    never = await model_calls.handle_org_model_calls(OrgModelCallsInput(org="beta"))
    assert never.enabled is True and never.updated_at is None


async def test_text_postgres_cannot_store_is_refused_before_any_statement(db: _Postgres) -> None:
    with pytest.raises(ValidationError) as e:
        await model_calls.handle_org_set_model_calls(
            OrgSetModelCallsInput(org="acme", enabled=False, reason="off\x00")
        )
    assert e.value.status_code == 422 and "reason holds a NUL" in str(e.value)
    assert db.log == [("row", "acme")] and db.rows == {}


async def test_every_process_reads_the_orgs_switched_off_from_postgres(db: _Postgres) -> None:
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org="acme", enabled=False))
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org="beta", enabled=True))
    db.log.clear()
    assert await customer.switched_off_orgs() == frozenset({"acme"})
    assert db.log == ["off"]


async def test_the_drop_pass_binds_the_long_off_orgs_in_place_of_the_subquery(
    db: _Postgres,
) -> None:
    from tests.unit.test_model_calls_switch import _DropCH

    db.rows["acme"] = {"enabled": False}
    db.rows["zeta"] = {"enabled": False}
    ch = _DropCH([])
    # gamma is off in this process's copy but not in Postgres: left out of the statement.
    assert await q.drop_waiting(frozenset({"acme", "gamma"}), older_than_days=7, ch=ch) == 0
    assert db.log == [("long_off", 7)]
    assert ch.params["orgs"] == ["acme"] and ch.params["days"] == 7
    assert "org_model_calls" not in ch.sql and "has({orgs:Array(String)}, org)" in ch.sql


async def test_the_drop_pass_with_no_org_off_long_enough_sends_no_clickhouse_statement(
    db: _Postgres,
) -> None:
    db.rows["acme"] = {"enabled": True}
    assert await q.drop_waiting(frozenset({"gamma"}), older_than_days=7, ch=_Refusing()) == 0
    assert db.log == [("long_off", 7)]
    db.log.clear()
    assert await q.drop_waiting(frozenset(), older_than_days=7, ch=_Refusing()) == 0
    assert db.log == []


# -- the upgrade's copy -----------------------------------------------------------------------


class _ClickHouse:
    """The ClickHouse table, answering the copy's page read in org order."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = sorted(rows, key=lambda r: r["org"])
        self.reads: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM loom.org_model_calls FINAL" in sql and "ORDER BY org" in sql
        self.reads.append(params)
        after = params.get("after", "")
        return [r for r in self.rows if r["org"] > after][: params["n"]]


def _ch_row(org: str, enabled: int = 0, reason: str = "", version: int = 5) -> dict[str, Any]:
    return {
        "org": org,
        "enabled": enabled,
        "reason": reason,
        "updated_by": "ops",
        "updated_at": datetime(2026, 1, 2, 3, 4, 5),
        "locked": 0,
        "locked_by": "",
        "version": version,
    }


async def _run(step: Any, db: _Postgres) -> int:
    """The pages of a step as `mode_steps.run_once` runs them, each in a transaction."""
    after, copied = None, 0
    while True:
        read = await step.page(after)
        async with db.transaction() as conn:
            if read.insert is not None:
                copied += await read.insert(conn)
        if read.last is None:
            return copied
        after = read.last


async def test_the_copy_leaves_out_the_orgs_deleting_or_deleted(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo, "_COPY_PAGE", 2)
    ch = _ClickHouse(
        [
            _ch_row("acme", reason="AI off\x00"),
            _ch_row("beta", enabled=1, version=6),
            _ch_row("gone"),  # deleted, with no deletion record
            _ch_row("leaving"),  # deleting, its deletion open
            _ch_row("zeta", version=7),
        ]
    )
    db.org_states = {"acme": "active", "gone": "deleted", "leaving": "deleting"}
    # A row an earlier pass copied, which the copy leaves as it is.
    db.rows["zeta"] = {**_ch_row("zeta", enabled=1, version=20), "enabled": True}
    copied = await _run(boot.MODE_STEPS[boot.COPY_MODEL_CALLS](ch, Unfinished()), db)
    assert copied == 2
    assert sorted(db.rows) == ["acme", "beta", "zeta"]
    acme = db.rows["acme"]
    assert acme["enabled"] is False and acme["reason"] == "AI off" and acme["version"] == 5
    assert acme["updated_at"] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert db.rows["beta"]["enabled"] is True and db.rows["zeta"]["version"] == 20
    # A cursor past each full page, and the retired orgs asked of each page's orgs.
    assert [r.get("after") for r in ch.reads] == [None, "beta", "leaving"]
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [
        ("retired", ["acme", "beta"]),
        ("retired", ["gone", "leaving"]),
        ("retired", ["zeta"]),
    ]


async def test_a_copy_of_nothing_inserts_nothing(db: _Postgres) -> None:
    assert await _run(repo.copy_step(_ClickHouse([]), _no_org_retired), db) == 0
    assert db.rows == {}


async def _no_org_retired(orgs: list[str]) -> list[str]:
    return []


# -- ClickHouse-only --------------------------------------------------------------------------


def test_clickhouse_only_reads_and_writes_clickhouse_and_no_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_model_calls_switch import _DropCH

    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "fetchrow", "execute", "transaction", "fetch_rows"):
        monkeypatch.setattr(pg, name, refused)
    ch = _DropCH([])
    asyncio.run(q.drop_waiting(frozenset({"acme"}), older_than_days=7, ch=ch))
    assert (
        "          AND org IN (\n"
        "              SELECT org FROM loom.org_model_calls FINAL\n"
        "              WHERE enabled = 0 AND updated_at < now64(3) - toIntervalDay({days:UInt32})\n"
        "          )\n"
    ) in ch.sql
    assert ch.params["orgs"] == ["acme"]

    class _Table:
        def __init__(self) -> None:
            self.sql: list[str] = []
            self.inserted: list[str] = []

        async def query_one(self, sql: str, **_: Any) -> None:
            self.sql.append(sql)

        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            self.sql.append(sql)
            return [{"org": "acme"}]

        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            self.inserted.append(table)

    table = _Table()
    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: table)
    switch_unread()
    try:
        assert asyncio.run(customer.switched_off_orgs()) == frozenset({"acme"})
    finally:
        switch_unread()
    assert asyncio.run(repo.get("acme", ch=table)) is None
    asyncio.run(repo.insert_row({"org": "acme"}, ch=table))
    assert table.sql == [
        "SELECT org FROM loom.org_model_calls FINAL WHERE enabled = 0",
        "SELECT enabled, reason, updated_by, updated_at, locked, locked_by "
        "FROM loom.org_model_calls FINAL WHERE org = {org:String} LIMIT 1",
    ]
    assert table.inserted == ["loom.org_model_calls"]


# -- the table --------------------------------------------------------------------------------


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.org_model_calls\n(\n", 1)[1]
    names = [line.split("`")[1] for line in clickhouse.split("\n)", 1)[0].splitlines()]
    migration = (ROOT / "schemas/pg_migrations/073_org_model_calls.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.org_model_calls (", 1)[1]
    columns = [line.split()[0] for line in body.split("\n)", 1)[0].strip().splitlines()]
    assert columns == names
    assert 'org text COLLATE "C" PRIMARY KEY' in migration
    assert "ON loom.org_model_calls (org) WHERE NOT enabled" in migration
    assert pg_model_calls._OFF.endswith("WHERE NOT enabled")  # the partial index's predicate

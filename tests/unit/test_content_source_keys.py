"""The keys content shards seal under (`server/knowledge/store/content_keys.py`) and their
place in the org's wrap retirement (`content_keys.RETIRED_KEY_TABLES`): the statements each
call sends, against a fake connection, and a census of the Postgres migrations. What the
statements do on Postgres is tests/integration/test_content_source_keys_pg.py's."""

from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core import content_keys as core_keys
from server.core.content_keys import RETIRED_KEY_TABLES
from server.erasure.store import key_retirement
from server.erasure.store.key_retirement import Retirement
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.store import content_keys
from tests.unit._pg_tables import migrated_sql

ROOT = Path(__file__).resolve().parents[2]
SOURCE = uuid.UUID(int=9)
KEY = bytes(range(32))
# The tables of keys under a hold key, not under the org's wrap key: they need no re-wrap.
UNDER_HOLD_KEY = {"loom.content_hold_source_keys"}


class _Conn:
    """Records each statement and answers `fetch` with `rows` and `execute` with
    `status`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, status: str = "") -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.rows = rows or []
        self.status = status

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return self.status

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        return self.rows

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return KEY

    def statements(self) -> list[str]:
        return [sql for sql, _ in self.sent]


async def test_the_read_makes_no_key_takes_no_lock_and_reads_again_each_request() -> None:
    row = {"namespace": "team", "source_id": SOURCE, "key_no": 2, "key": KEY}
    conn = _Conn([row, {**row, "key_no": 1, "key": None}])
    refs = [("team", SOURCE, 2), ("team", SOURCE, 1), ("team", SOURCE, 2)]
    assert await content_keys.read_keys(conn, "acme", refs) == {("team", SOURCE, 2): KEY}
    [(sql, args)] = conn.sent
    assert sql == content_keys._READ
    assert args == ("acme", ["team", "team"], [SOURCE, SOURCE], [1, 2])
    for made in ("INSERT", "UPDATE", "DELETE", "pg_advisory", "gen_random_bytes"):
        assert made not in sql, made
    # By number: a key made later at the same address is never an earlier one's.
    assert "k.key_no = m.key_no" in sql
    await content_keys.read_keys(conn, "acme", refs)
    assert len(conn.sent) == 2  # no cache: the second request reads its keys again
    assert await content_keys.read_keys(conn, "acme", []) == {}
    assert len(conn.sent) == 2


async def test_the_writer_takes_the_orgs_key_lock_shared_then_makes_then_reads_back() -> None:
    conn = _Conn([{"namespace": "team", "source_id": DIRECT, "key_no": 3, "key": KEY}])
    found = await content_keys.writer_keys(conn, "acme", [("team", DIRECT), ("team", SOURCE)])
    assert found == {("team", DIRECT): (3, KEY)}
    assert conn.statements() == [
        core_keys._LOCK_ORGS,
        core_keys._FIRST_WRAPS,
        content_keys._MAKE,
        content_keys._SEALING,
    ]
    assert "pg_advisory_xact_lock_shared" in core_keys._LOCK_ORGS
    assert conn.sent[0][1] == (["acme"],)
    writable = ("acme", ["team", "team"], [DIRECT, SOURCE], ["active", "moving"])
    assert conn.sent[2][1] == writable and conn.sent[3][1] == writable
    # Both the make and the read back check the namespace's state and the source's registry
    # row; a dropping or restoring namespace and a removed source take no key.
    for sql in (content_keys._MAKE, content_keys._SEALING):
        assert "d.state = ANY($4::text[])" in sql
        assert "s.active AND NOT s.pending_delete" in sql
    assert "coalesce(last.key_no, 0) + 1" in content_keys._MAKE
    assert "last.wrapped IS NULL" in content_keys._MAKE


async def test_a_delete_keeps_its_rows_keyless_and_marks_the_org_only_when_it_deleted() -> None:
    conn = _Conn(status="UPDATE 2")
    assert await content_keys.delete_source_keys(conn, "acme", "team", [SOURCE], "saga") == 2
    assert conn.statements() == [content_keys._DELETE_SOURCES, core_keys._MARK]
    assert conn.sent[1][1] == ("acme", ["saga"])
    assert "SET wrapped = NULL, generation = NULL" in content_keys._DELETE_SOURCES
    conn = _Conn(status="UPDATE 0")
    assert await content_keys.delete_namespace_keys(conn, "acme", ["team"]) == 0
    assert conn.statements() == [content_keys._DELETE_NAMESPACES]
    assert "DELETE" not in content_keys._DELETE_NAMESPACES


def _created(sql: str) -> dict[str, str]:
    """Each table the migrations create, with its body."""
    return dict(
        re.findall(r"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS (loom\.\w+) \((.*?)\n\)", sql, re.S)
    )


def test_every_content_key_table_under_the_wrap_key_is_retired() -> None:
    """A `loom.content_*_keys` table is `loom.content_keys` (the walk's), a table of
    `RETIRED_KEY_TABLES`, or one whose keys are under a hold key; a planted one fails."""
    retired = {t.table for t in RETIRED_KEY_TABLES}

    def unretired(sql: str) -> set[str]:
        tables = set(_created(sql))
        keys = {t for t in tables if re.fullmatch(r"loom\.content_\w*keys", t)}
        return keys - retired - UNDER_HOLD_KEY - {"loom.content_keys"}

    assert unretired(migrated_sql()) == set()
    planted = "CREATE TABLE IF NOT EXISTS loom.content_planted_keys (\n    org text\n);"
    assert unretired(migrated_sql() + "\n" + planted) == {"loom.content_planted_keys"}


def test_each_retired_tables_columns_are_in_the_migrations() -> None:
    sql = migrated_sql()
    tables = _created(sql)
    for t in RETIRED_KEY_TABLES:
        body = tables[t.table] + "".join(
            re.findall(rf"ALTER TABLE {re.escape(t.table)}\b([^;]*);", sql)
        )
        for column in ("org", *t.ids, t.key, t.generation):
            assert re.search(rf"\b{column}\b", body), (t.table, column)


def test_the_source_key_table_holds_no_memory_content_and_says_why() -> None:
    assert "wrapped key material" in PG_NO_MEMORY_CONTENT["loom.content_source_keys"]


class _PageConn:
    """Answers each table pass read: `left` maps a table to the rows a page re-wraps and
    the rows still under the generation after it."""

    def __init__(self, left: dict[str, tuple[int, int]]) -> None:
        self.left = left
        self.sent: list[str] = []
        self.table = ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append(sql)
        if sql.startswith(key_retirement._EXPLAIN):
            self.table = next(t for t in self.left if f" {t} " in sql)
            return '[{"Plan": {"WAL Bytes": 10, "Shared Read Blocks": 0}}]'
        return True  # the election fence

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, str]:
        done, left = self.left[self.table]
        return {"done": str(done), "left": str(left)}

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append(sql)
        return ""


@pytest.fixture
def page_conn(monkeypatch: pytest.MonkeyPatch) -> Any:
    import contextlib

    from server.core import election_fence

    def make(left: dict[str, tuple[int, int]]) -> _PageConn:
        conn = _PageConn(left)

        @contextlib.asynccontextmanager
        async def transaction() -> Any:
            yield conn

        monkeypatch.setattr(election_fence, "transaction", transaction)
        return conn

    return make


async def test_the_table_pass_covers_every_retired_table_and_ends_once_none_is_left(
    page_conn: Any,
) -> None:
    r = Retirement("acme", 4, 0, None, None, None)
    conn = page_conn({t.table: (0, 0) for t in RETIRED_KEY_TABLES})
    cost, table, held = await key_retirement.table_page(r)
    assert table is None and not held
    paged = [s for s in conn.sent if "UPDATE" in s]
    assert [next(t.table for t in RETIRED_KEY_TABLES if f" {t.table} " in s) for s in paged] == [
        t.table for t in RETIRED_KEY_TABLES
    ]
    assert cost.wal == 20 * len(RETIRED_KEY_TABLES)
    # A table with rows left is paged, and the pass stops there for the turn.
    first, second = (t.table for t in RETIRED_KEY_TABLES[:2])
    conn = page_conn({first: (0, 0), second: (3, 0)})
    assert (await key_retirement.table_page(r))[1:] == (RETIRED_KEY_TABLES[1], False)
    assert key_retirement._STEPPED in conn.sent
    # Only rows another transaction holds are left: the caller waits for them.
    conn = page_conn({first: (0, 2), second: (0, 0)})
    assert (await key_retirement.table_page(r))[1:] == (RETIRED_KEY_TABLES[0], True)


def test_every_statement_on_a_retired_table_runs_measured() -> None:
    """The table pass's statements are arguments of `measured`, so the pace counts them."""
    tree = ast.parse((ROOT / "server/erasure/store/key_retirement.py").read_text())
    builders = {"_table_page", "_table_left", "_table_held"}
    measured = {
        id(n.args[1])
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "measured"
    }
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") in builders
    ]
    assert len(calls) == 3 and all(id(n) in measured for n in calls)


def test_every_retired_statement_rewraps_only_the_retired_generation_of_one_org() -> None:
    for t in RETIRED_KEY_TABLES:
        page = key_retirement._table_page(t)
        assert f"WHERE org = $1 AND {t.generation} = $2" in page
        assert "FOR UPDATE SKIP LOCKED" in page
        held = key_retirement._table_held(t)
        assert f"k.org = $1 AND k.{t.generation} = $2" in held
        assert "SKIP LOCKED" not in held

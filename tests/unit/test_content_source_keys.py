"""The keys content shards seal under (`server/knowledge/store/source_keys.py`) and their
place in the org's wrap retirement (`content_keys.RETIRED_KEY_TABLES`): the statements each
call sends, against a fake connection, and censuses of the Postgres migrations and of the
statements that make keys. What the statements do on Postgres is
tests/integration/test_content_source_keys_pg.py's."""

from __future__ import annotations

import ast
import contextlib
import json
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from server.core import content_keys as core_keys
from server.core import election_fence
from server.core.content_keys import HOLD_WRAPPED_TABLES, RETIRED_KEY_TABLES
from server.erasure.store import key_retirement
from server.erasure.store.key_retirement import Cost, Retirement, TablePage
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from server.erasure.workers import content_key_retire
from server.knowledge.domain.content_seal import DIRECT, SourceKey, SpeakerKey
from server.knowledge.store import source_keys
from tests.unit._pg_tables import migrated_sql
from tests.unit.test_content_key_retirement import wraps_read_once

ROOT = Path(__file__).resolve().parents[2]
SOURCE = uuid.UUID(int=9)
KEY = bytes(range(32))


class _Conn:
    """Records each statement and answers `fetch` with `rows`, `fetchrow` with the first of
    them (None for none) and `execute` with `status`."""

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

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.sent.append((sql, args))
        return self.rows[0] if self.rows else None

    def statements(self) -> list[str]:
        return [sql for sql, _ in self.sent]


async def test_the_read_makes_no_key_takes_no_lock_and_reads_again_each_request() -> None:
    conn = _Conn([{"namespace": "team", "source_id": SOURCE, "key_no": 2, "key": KEY}])
    refs = [("team", SOURCE, 2), ("team", SOURCE, 1), ("team", SOURCE, 2)]
    assert await source_keys.read_keys(conn, "acme", refs) == {("team", SOURCE, 2): SourceKey(KEY)}
    [(sql, args)] = conn.sent
    assert sql == source_keys._READ
    assert args == ("acme", ["team", "team"], [SOURCE, SOURCE], [1, 2])
    for made in ("INSERT", "UPDATE", "DELETE", "pg_advisory", "gen_random_bytes"):
        assert made not in sql, made
    # By number: a key made later at the same address is never an earlier one's.
    assert "k.key_no = m.key_no" in sql
    assert "k.wrapped IS NOT NULL" in sql
    await source_keys.read_keys(conn, "acme", refs)
    assert len(conn.sent) == 2  # no cache: the second request reads its keys again
    assert await source_keys.read_keys(conn, "acme", []) == {}
    assert len(conn.sent) == 2


async def test_a_key_row_whose_wrap_is_gone_raises_and_is_never_left_out() -> None:
    """The statements read only rows that hold a key, so a NULL unwrap is a missing wrap:
    an internal error, not a key erased or an address that takes no writes."""
    unwrapped = {"namespace": "team", "source_id": SOURCE, "key_no": 2, "key": None}
    with pytest.raises(
        RuntimeError, match="^the org 'acme' has a content shard key whose wrap is gone$"
    ):
        await source_keys.read_keys(_Conn([unwrapped]), "acme", [("team", SOURCE, 2)])
    with pytest.raises(RuntimeError, match="wrap is gone"):
        await source_keys.writer_keys(_Conn([unwrapped]), "acme", [("team", SOURCE)])
    assert "last.wrapped IS NOT NULL" in source_keys._SEALING
    with pytest.raises(RuntimeError, match="wrap is gone"):
        await source_keys.speaker_key(_Conn([{"key": None}]), "acme")


async def test_the_speaker_key_is_read_unwrapped_and_none_for_an_org_with_no_row() -> None:
    conn = _Conn([{"key": KEY}])
    assert await source_keys.speaker_key(conn, "acme") == SpeakerKey(KEY)
    assert conn.sent == [(source_keys._SPEAKER_KEY, ("acme",))]
    assert "loom.content_speaker_keys" in source_keys._SPEAKER_KEY
    assert await source_keys.speaker_key(_Conn(), "acme") is None


async def test_a_batchs_key_statement_reads_the_speaker_key_only_when_asked() -> None:
    def row(kind: str, key_no: int | None) -> dict[str, Any]:
        ns, source = (None, None) if key_no is None else ("team", SOURCE)
        return {"kind": kind, "namespace": ns, "source_id": source, "key_no": key_no, "key": KEY}

    conn = _Conn([row("seal", 2), row("read", 1), row("speaker", None)])
    found = await source_keys.batch_keys(
        conn, "acme", [("team", SOURCE)], [("team", SOURCE, 1)], "team", speaker=True
    )
    assert found == source_keys.BatchKeys(
        {("team", SOURCE): (2, SourceKey(KEY))},
        {("team", SOURCE, 1): SourceKey(KEY)},
        [],
        speaker=SpeakerKey(KEY),
    )
    [(sql, args)] = conn.sent
    assert sql == source_keys._BATCH and args[-1] is True
    assert "k.org = $1 AND $9::boolean" in sql
    unasked = _Conn()
    assert (await source_keys.batch_keys(unasked, "acme", [], [], "team")).speaker is None
    assert unasked.sent[0][1][-1] is False


async def test_the_speaker_key_is_made_under_the_orgs_key_lock_shared() -> None:
    conn = _Conn()
    await core_keys.make_speaker_key(conn, "acme")
    assert conn.statements() == [
        core_keys._LOCK_ORGS,
        core_keys._FIRST_WRAPS,
        core_keys._INSERT_SPEAKER_KEY,
    ]
    assert "gen_random_bytes(32)" in core_keys._INSERT_SPEAKER_KEY


async def test_the_writer_takes_the_orgs_key_lock_shared_then_makes_then_reads_back() -> None:
    conn = _Conn([{"namespace": "team", "source_id": DIRECT, "key_no": 3, "key": KEY}])
    found = await source_keys.writer_keys(conn, "acme", [("team", DIRECT), ("team", SOURCE)])
    assert found == {("team", DIRECT): (3, SourceKey(KEY))}
    assert conn.statements() == [
        core_keys._LOCK_ORGS,
        core_keys._FIRST_WRAPS,
        source_keys._MAKE,
        source_keys._SEALING,
    ]
    assert "pg_advisory_xact_lock_shared" in core_keys._LOCK_ORGS
    assert conn.sent[0][1] == (["acme"],)
    writable = ("acme", ["team", "team"], [DIRECT, SOURCE], ["active", "moving"])
    assert conn.sent[2][1] == writable and conn.sent[3][1] == writable
    # Both the make and the read back check the namespace's state and the source's registry
    # row; a dropping or restoring namespace and a removed source take no key.
    for sql in (source_keys._MAKE, source_keys._SEALING):
        assert "d.state = ANY($4::text[])" in sql
        assert "s.active AND NOT s.pending_delete" in sql
    assert "coalesce(last.key_no, 0) + 1" in source_keys._MAKE
    assert "last.wrapped IS NULL" in source_keys._MAKE


async def test_the_cutover_takes_keys_for_registered_sources_whatever_their_state() -> None:
    """Fails when the content tier's cutover, which copies the documents of an inactive
    source or one being deleted under its key, gets no key for such a source, or when a
    namespace that takes no writes gets one."""
    conn = _Conn([{"namespace": "team", "source_id": SOURCE, "key_no": 1, "key": KEY}])
    found = await source_keys.writer_keys(conn, "acme", [("team", SOURCE)], registered=True)
    assert found == {("team", SOURCE): (1, SourceKey(KEY))}
    assert conn.statements()[2:] == [source_keys._MAKE_REGISTERED, source_keys._SEALING_REGISTERED]
    for sql in (source_keys._MAKE_REGISTERED, source_keys._SEALING_REGISTERED):
        assert "d.state = ANY($4::text[])" in sql
        assert "FROM loom.knowledge_sources s" in sql
        assert "s.active" not in sql and "pending_delete" not in sql


async def test_a_delete_keeps_each_addresss_last_row_and_marks_the_org_last() -> None:
    """A delete clears the keys, deletes each address's keyless rows below its last, and
    marks the org owed a retirement as its last statement, only when it cleared a key. A
    source's keys go in every namespace that holds them."""
    conn = _Conn(status="UPDATE 2")
    assert await source_keys.delete_source_keys(conn, "acme", [SOURCE], "saga") == 2
    assert conn.statements() == [
        source_keys._CLEAR_SOURCES,
        source_keys._DROP_SOURCES,
        core_keys._MARK,
    ]
    assert conn.sent[0][1] == conn.sent[1][1] == ("acme", [SOURCE])
    assert conn.sent[2][1] == ("acme", ["saga"])
    assert "namespace" not in source_keys._CLEAR_SOURCES
    assert "WHERE k.org = $1 AND k.source_id = ANY($2::uuid[]) AND" in source_keys._DROP_SOURCES
    # The direct-write key is every namespace's: it goes with its namespace alone.
    with pytest.raises(ValueError, match="goes with its namespace"):
        await source_keys.delete_source_keys(_Conn(), "acme", [SOURCE, DIRECT])
    conn = _Conn(status="UPDATE 1")
    assert await source_keys.delete_namespace_keys(conn, "acme", ["team"]) == 1
    assert conn.statements() == [
        source_keys._CLEAR_NAMESPACES,
        source_keys._DROP_NAMESPACES,
        core_keys._MARK,
    ]
    conn = _Conn(status="UPDATE 0")
    assert await source_keys.delete_namespace_keys(conn, "acme", ["team"]) == 0
    assert conn.statements() == [source_keys._CLEAR_NAMESPACES]
    for clear in (source_keys._CLEAR_SOURCES, source_keys._CLEAR_NAMESPACES):
        assert "SET wrapped = NULL, generation = NULL" in clear and "DELETE" not in clear
    for drop in (source_keys._DROP_SOURCES, source_keys._DROP_NAMESPACES):
        assert "k.wrapped IS NULL" in drop
        assert "k.key_no < (SELECT max(n.key_no)" in drop


def _created(sql: str) -> dict[str, str]:
    """Each table the migrations create, with its body, with or without IF NOT EXISTS."""
    return dict(
        re.findall(
            r"CREATE (?:UNLOGGED )?TABLE (?:IF NOT EXISTS )?(loom\.\w+) \((.*?)\n\)", sql, re.S
        )
    )


def test_every_content_key_table_in_the_migrations_is_retired() -> None:
    """A `loom.content_*keys` table is `loom.content_keys` (the walk's), a table of
    `RETIRED_KEY_TABLES` or one under a hold's key (`HOLD_WRAPPED_TABLES`); a planted one
    fails."""
    retired = {t.table for t in RETIRED_KEY_TABLES} | set(HOLD_WRAPPED_TABLES)

    def unretired(sql: str) -> set[str]:
        tables = set(_created(sql))
        keys = {t for t in tables if re.fullmatch(r"loom\.content_\w*keys", t)}
        return keys - retired - {"loom.content_keys"}

    assert unretired(migrated_sql()) == set()
    for planted in (
        "CREATE TABLE IF NOT EXISTS loom.content_planted_keys (\n    org text\n);",
        "CREATE TABLE loom.content_planted_keys (\n    org text\n);",
    ):
        assert unretired(migrated_sql() + "\n" + planted) == {"loom.content_planted_keys"}
    # `loom.content_keys` itself is made with a bare CREATE TABLE: the census sees that form.
    assert "loom.content_keys" in _created(migrated_sql())


def _wrapping_inserts(source: str) -> set[str]:
    """The tables an f-string of `source` inserts into, wrapping under the org's newest wrap
    (`content_keys.newest_wrap_sql`)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.JoinedStr):
            continue
        called = {
            ast.unparse(v.value.func)
            for v in node.values
            if isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Call)
        }
        if any(c.endswith("newest_wrap_sql") for c in called):
            text = "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
            found |= set(re.findall(r"INSERT INTO (loom\.\w+)", text))
    return found


def test_every_table_a_key_is_wrapped_into_is_retired() -> None:
    """A statement that makes a key under the org's newest wrap inserts it into
    `loom.content_keys` or a table of `RETIRED_KEY_TABLES`, whatever the table's name, and
    each of those tables has such a statement; a planted one fails."""
    made: set[str] = set()
    for path in (ROOT / "server").rglob("*.py"):
        text = path.read_text()
        if "newest_wrap_sql" in text:
            made |= _wrapping_inserts(text)
    assert made == {"loom.content_keys", *(t.table for t in RETIRED_KEY_TABLES)}
    planted = (
        'SQL = f"INSERT INTO loom.planted_hold (org, wrapped) SELECT $1, w.key '
        "FROM {newest_wrap_sql('$1')} AS w\""
    )
    assert _wrapping_inserts(planted) == {"loom.planted_hold"}


def test_each_retired_tables_columns_are_in_the_migrations() -> None:
    sql = migrated_sql()
    tables = _created(sql)
    for t in RETIRED_KEY_TABLES:
        body = tables[t.table] + "".join(
            re.findall(rf"ALTER TABLE {re.escape(t.table)}\b([^;]*);", sql)
        )
        for column in ("org", *t.ids, "wrapped", "generation"):
            assert re.search(rf"\b{column}\b", body), (t.table, column)


def test_a_table_page_reads_a_range_of_the_primary_key_past_its_cursor() -> None:
    """The table pass pages a table by a range of its primary key from the cursor, which
    the primary key's index serves, so a page reads no row an earlier page passed; and no
    index of a retired table names `generation`, so a re-wrap changes no index entry."""
    t = core_keys.RetiredKeyTable("loom.t", ("namespace", "source_id", "key_no"))
    ids = "(namespace, source_id, key_no)"
    order = f"ORDER BY org, namespace, source_id, key_no LIMIT {key_retirement.KEY_PAGE_ROWS}"
    assert f"FROM loom.t WHERE org = $1 {order}" in key_retirement._table_page_end(t, None)
    after = ["team", str(SOURCE), 2]
    end = key_retirement._table_page_end(t, after)
    assert f"FROM loom.t WHERE org = $1 AND {ids} > ($2, $3, $4) {order}" in end
    page = key_retirement._table_rewrap(t, after, "FOR UPDATE")
    assert f"generation = $2 AND {ids} <= ($3, $4, $5) AND {ids} > ($6, $7, $8) FOR" in page
    # A table keyed by `org` alone holds one row an org: one page, and nothing past it.
    one = core_keys.RetiredKeyTable("loom.one", ())
    first = key_retirement._table_page_end(one, None)
    assert "FROM loom.one WHERE org = $1 ORDER BY org LIMIT" in first
    assert "FROM loom.one WHERE org = $1 AND false ORDER BY" in key_retirement._table_page_end(
        one, []
    )
    assert "WHERE org = $1 AND generation = $2 FOR" in key_retirement._table_rewrap(
        one, None, "FOR UPDATE"
    )
    sql = migrated_sql()
    for t in RETIRED_KEY_TABLES:
        for index in re.findall(rf"CREATE [^;]*INDEX [^;]* ON {re.escape(t.table)}\b[^;]*", sql):
            assert "generation" not in index, index


def test_the_key_tables_hold_no_memory_content_and_say_why() -> None:
    for table in (
        "loom.content_source_keys",
        "loom.content_speaker_keys",
        "loom.content_hold_keys",
        "loom.content_hold_source_keys",
    ):
        assert "wrapped key material" in PG_NO_MEMORY_CONTENT[table]


LAST = ["team", str(SOURCE), 3]


class _PageConn:
    """Answers each table pass read: `pages` maps a table to the rows of its next page past
    the cursor and how many of them another transaction holds once the page re-wrapped the
    rest."""

    def __init__(self, pages: dict[str, tuple[int, int]]) -> None:
        self.pages = pages
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.table = ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        if sql.startswith(key_retirement._EXPLAIN):
            self.table = next(t for t in self.pages if f" {t} " in sql)
            return '[{"Plan": {"WAL Bytes": 10, "Shared Read Blocks": 0}}]'
        assert sql == key_retirement._LEFT
        return str(self.pages[self.table][1])

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, str]:
        self.sent.append((sql, args))
        assert sql == key_retirement._PAGE_END
        return {"rows": str(self.pages[self.table][0]), "last": json.dumps(LAST)}

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return ""


@pytest.fixture
def page_conn(monkeypatch: pytest.MonkeyPatch) -> Any:
    def make(pages: dict[str, tuple[int, int]]) -> _PageConn:
        conn = _PageConn(pages)

        @contextlib.asynccontextmanager
        async def transaction() -> Any:
            yield conn

        monkeypatch.setattr(election_fence, "transaction", transaction)
        return conn

    return make


async def test_the_table_pass_pages_each_table_past_its_cursor_and_ends_after_the_last(
    page_conn: Any,
) -> None:
    first, second = RETIRED_KEY_TABLES[:2]
    # No row past the cursor in any table: the pass is over, and nothing was re-wrapped.
    r = Retirement("acme", 4, 0, None, None, None)
    conn = page_conn({t.table: (0, 0) for t in RETIRED_KEY_TABLES})
    page = await key_retirement.table_page(r)
    assert page.table is None and page.cost.wal == 10 * len(RETIRED_KEY_TABLES)
    assert not [sql for sql, _ in conn.sent if "UPDATE" in sql]
    # A page re-wraps its rows, and with none held the cursor moves past its last row.
    conn = page_conn({first.table: (0, 0), second.table: (1, 0)})
    page = await key_retirement.table_page(r)
    assert (page.table, page.after, page.last, page.held) == (second, None, LAST, 0)
    assert conn.sent[-1] == (key_retirement._TABLE_CURSOR, ("acme", 4, second.table, LAST))
    # A cursor starts the pass in its table, past its row; a page with held rows keeps it.
    after = ["team", str(SOURCE), 1]
    r = Retirement("acme", 4, 0, None, None, None, first.table, after)
    conn = page_conn({first.table: (key_retirement.KEY_PAGE_ROWS, 2)})
    page = await key_retirement.table_page(r)
    assert (page.table, page.after, page.last, page.held) == (first, after, LAST, 2)
    assert conn.sent[0][1] == ("acme", *after)
    assert conn.sent[-1] == (key_retirement._STEPPED, ("acme", 4))
    # A cursor in the last table reads no earlier one.
    last = RETIRED_KEY_TABLES[-1]
    r = Retirement("acme", 4, 0, None, None, None, last.table, [])
    conn = page_conn({last.table: (0, 0)})
    assert (await key_retirement.table_page(r)).table is None
    measured = [sql for sql, _ in conn.sent if sql.startswith(key_retirement._EXPLAIN)]
    assert measured and all(f" {last.table} " in sql for sql in measured)


@pytest.fixture
def table_pass(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`_table_pass`'s store calls, with a table page that leaves held rows."""
    calls: list[str] = []
    table = RETIRED_KEY_TABLES[0]

    async def table_page(r: Retirement) -> TablePage:
        calls.append("page")
        return TablePage(Cost(), table, None, LAST, held=1)

    async def rewrap_held_rows(r: Retirement, page: TablePage) -> Cost:
        assert page.table is not None
        calls.append(f"held {page.table.table}")
        return Cost()

    async def finish(r: Retirement) -> bool:
        raise AssertionError("the wrap goes only once the pass has passed every table")

    monkeypatch.setattr(key_retirement, "table_page", table_page)
    monkeypatch.setattr(key_retirement, "rewrap_held_rows", rewrap_held_rows)
    monkeypatch.setattr(key_retirement, "finish", finish)
    monkeypatch.setattr(content_key_retire, "_resume_at", 0.0)
    return calls


async def test_a_table_page_that_left_held_rows_waits_for_them(
    table_pass: list[str],
) -> None:
    outcome: Counter[str] = Counter()
    skipped: set[str] = set()
    r = Retirement("acme", 4, 0, None, None, None)
    await content_key_retire._table_pass(r, outcome, skipped)
    assert table_pass == ["page", f"held {RETIRED_KEY_TABLES[0].table}"]
    assert outcome == {"table_pages": 1} and not skipped


async def test_a_held_row_whose_wait_timed_out_leaves_the_org_to_the_next_pass(
    table_pass: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def waited(r: Retirement, page: TablePage) -> Cost:
        table_pass.append("waited")
        raise key_retirement.LockWaited("a lock wait past 1s")

    monkeypatch.setattr(key_retirement, "rewrap_held_rows", waited)
    outcome: Counter[str] = Counter()
    skipped: set[str] = set()
    r = Retirement("acme", 4, 0, None, None, None)
    await content_key_retire._table_pass(r, outcome, skipped)
    assert table_pass == ["page", "waited"]
    assert outcome == {"table_pages": 1, "rows_waited": 1} and skipped == {"acme"}


def test_every_statement_on_a_retired_table_runs_measured() -> None:
    """The table pass's statements are arguments of `measured`, so the pace counts them."""
    tree = ast.parse((ROOT / "server/erasure/store/key_retirement.py").read_text())
    builders = {"_table_page_end", "_table_rewrap", "_table_left"}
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
    assert len(calls) == 4 and all(id(n) in measured for n in calls)


def test_every_retired_statement_rewraps_only_the_retired_generation_of_one_org() -> None:
    for t in RETIRED_KEY_TABLES:
        for after in (None, ["x"] * len(t.ids)):
            page = key_retirement._table_rewrap(t, after, key_retirement._SKIP_HELD)
            assert "WHERE org = $1 AND generation = $2" in page
            assert "k.org = $1" in page and "k.generation = $2" in page
            assert "FOR UPDATE SKIP LOCKED" in page
            held = key_retirement._table_rewrap(t, after, key_retirement._WAIT_HELD)
            assert "k.generation = $2" in held and "SKIP LOCKED" not in held


def test_each_table_rewrap_reads_the_two_wraps_once_a_statement() -> None:
    """A table page, its held rows skipped or waited for, reads the org's two wraps once,
    not once for each row it re-wraps."""
    for t in RETIRED_KEY_TABLES:
        for after in (None, ["x"] * len(t.ids)):
            for lock in (key_retirement._SKIP_HELD, key_retirement._WAIT_HELD):
                wraps_read_once(key_retirement._table_rewrap(t, after, lock), "$2", "page, w")

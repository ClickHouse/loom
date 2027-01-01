"""The retirement of an org's content key wrap and the rewrite of the tables of keys
(`server/erasure/store/key_retirement.py`, `server/erasure/store/key_tables.py`, the
`content_key_retire` and `key_tables_rewrite` workers): the statements each step sends, in
order, against fake connections. What the statements do on Postgres is
tests/integration/test_pg_content_keys.py's."""

from __future__ import annotations

import ast
import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from server.core import election_fence, pg
from server.erasure.store import key_retirement, key_tables
from server.erasure.store.key_retirement import Cost, Retirement
from server.erasure.workers import content_key_retire

ROOT = Path(__file__).resolve().parents[2]
PART = "loom.content_keys_7"
KEY = ("n", UUID(int=5))
# where a claim found its partition stored: the cluster's system identifier and the file
FILE = "7106954305842380838/16385"


class _Conn:
    """A Postgres connection that records each statement with its arguments and answers from
    `answers` (a statement's first words to its answer), and a plan's cost for every
    EXPLAIN."""

    def __init__(self, **answers: Any) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.answers = answers
        self.plan = {"WAL Bytes": 100, "Shared Read Blocks": 2}
        self.raises: dict[str, Exception] = {}

    def _answer(self, sql: str) -> Any:
        for start, error in self.raises.items():
            if sql.startswith(start):
                raise error
        if sql.startswith(key_retirement._EXPLAIN):
            return json.dumps([{"Plan": self.plan}])
        return next((a for start, a in self.answers.items() if start in sql), None)

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        self._answer(sql)
        return ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return self._answer(sql)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.sent.append((sql, args))
        return self._answer(sql)

    def statements(self) -> list[str]:
        return [sql for sql, _ in self.sent]


def _in_transactions(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        conn.sent.append(("BEGIN", ()))
        yield conn
        conn.sent.append(("COMMIT", ()))

    monkeypatch.setattr(election_fence, "transaction", transaction)
    monkeypatch.setattr(pg, "transaction", transaction)


def test_every_walker_statement_on_the_keys_runs_measured() -> None:
    """Each statement the retirement sends on an org's key partition (`part`) is an argument
    of `measured`, so the pace counts its WAL and its reads; no statement reads the cell's
    WAL position, which another session's writes would move."""
    tree = ast.parse((ROOT / "server/erasure/store/key_retirement.py").read_text())
    builders = {
        f.name
        for f in tree.body
        if isinstance(f, ast.FunctionDef) and "{part}" in ast.unparse(f).replace("'", "")
    }
    assert builders == {
        "_heap_page",
        "_key_page_end",
        "_key_page",
        "_held",
        "_lock_row",
        "_rewrap_row",
    }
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
    inline = [
        n
        for f in tree.body
        if isinstance(f, ast.AsyncFunctionDef)
        for n in ast.walk(f)
        if isinstance(n, ast.JoinedStr) and "{part}" in ast.unparse(n).replace("'", "")
    ]
    assert len(calls) == 7 and len(inline) == 1
    assert all(id(n) in measured for n in [*calls, *inline])
    for path in (ROOT / "server").rglob("*.py"):
        assert "pg_current_wal" not in path.read_text(), path


async def test_measured_runs_the_statement_under_explain_and_reads_its_cost() -> None:
    conn = _Conn()
    cost = await key_retirement.measured(conn, "UPDATE t SET a = 1 WHERE b = $1", "x")
    assert conn.sent == [
        (
            "EXPLAIN (ANALYZE, TIMING OFF, WAL, BUFFERS, FORMAT JSON) UPDATE t SET a = 1 "
            "WHERE b = $1",
            ("x",),
        )
    ]
    assert (cost.wal, cost.read) == (100, 2 * 8192)
    # The pool's JSON codec hands the plan back decoded.

    class _Decoded(_Conn):
        async def fetchval(self, sql: str, *args: Any) -> Any:
            return [{"Plan": {"Shared Read Blocks": 1}}]

    assert await key_retirement.measured(_Decoded(), "SELECT 1") == Cost(0, 8192)


def test_claims_go_oldest_owed_first_and_turns_to_the_oldest_page() -> None:
    """A due org is owed, has no retirement in progress, and was not claimed within the
    interval, so the erasures of an interval share one retirement; the refused orgs are left
    out of both reads."""
    due = key_retirement._DUE
    assert "r.owed_since IS NOT NULL AND r.retiring IS NULL" in due
    assert "r.claimed_at <= now() - make_interval(secs => $1)" in due
    assert "r.org <> ALL($2::text[])" in due
    assert due.rstrip().endswith("ORDER BY r.owed_since, r.org")
    following = key_retirement._NEXT
    assert "r.org <> ALL($1::text[])" in following
    assert following.rstrip().endswith("ORDER BY r.stepped_at, r.org LIMIT 1")


@pytest.mark.parametrize("heap", [True, False])
async def test_a_claim_updates_the_row_then_takes_the_lock_alone_then_makes_the_wrap(
    monkeypatch: pytest.MonkeyPatch, heap: bool
) -> None:
    """The claim commits after the local flush, so the org's inserts queued behind its lock
    wait for no standby; a heap-order org's claim reads the partition's file before the
    locks and its size under the lock, so a rewrite between the two reads leaves the walk in
    another file."""
    from server.core import org_registry

    conn = _Conn(
        **{
            "pg_control_system": FILE,
            "UPDATE loom.content_key_retirements r": 3,
            "SELECT (SELECT": PART,
        }
    )
    conn.answers["pg_relation_size"] = 40
    _in_transactions(monkeypatch, conn)
    assert await key_retirement.claim("o", heap)
    expected: list[tuple[str, tuple[Any, ...]]] = [
        ("BEGIN", ()),
        ("SET LOCAL lock_timeout = '50ms'", ()),
        ("SET LOCAL synchronous_commit = local", ()),
    ]
    if heap:
        expected += [(key_retirement._PARTITION, ("o",)), (key_retirement._FILE, (PART,))]
    expected += [
        (key_retirement._CLAIM, ("o",)),
        (key_retirement._LOCK_ALONE, ("o",)),
        (key_retirement._NEW_WRAP, ("o", 4)),
    ]
    if heap:
        expected += [
            (key_retirement._BLOCKS, (PART,)),
            (key_retirement._END_BLOCK, ("o", 40, FILE)),
        ]
    assert conn.sent == [*expected, ("COMMIT", ())]
    assert org_registry.LOCAL_COMMIT == "SET LOCAL synchronous_commit = local"
    assert "pg_advisory_xact_lock(hashtextextended('loom.content_keys/'" in (
        key_retirement._LOCK_ALONE
    )


async def test_a_claim_whose_row_is_gone_or_not_due_makes_no_wrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()  # the UPDATE found no row
    _in_transactions(monkeypatch, conn)
    assert not await key_retirement.claim("o", True)
    assert conn.statements()[-2:] == [key_retirement._CLAIM, "COMMIT"]


@pytest.mark.parametrize("held", [[], [["n", str(UUID(int=5))]]])
async def test_a_heap_page_moves_the_cursor_past_its_blocks_once_none_is_held(
    monkeypatch: pytest.MonkeyPatch, held: list[Any]
) -> None:
    """The blocks' rows no other transaction holds are re-wrapped, and those still under the
    generation come back through a transaction setting: the cursor moves past the blocks
    only once none is, and a held row's turn steps the retirement in place."""
    conn = _Conn(**{"SELECT (SELECT": PART})
    conn.answers[key_retirement._SETTINGS] = {"held": json.dumps(held)}
    _in_transactions(monkeypatch, conn)
    cost, rows = await key_retirement.heap_page(Retirement("o", 1, 32, 40, None, FILE))
    assert cost == Cost(200, 4 * 8192)
    assert rows == [(ns, UUID(i)) for ns, i in held]
    blocks = ("o", (32, 0), (40, 0), 1)
    assert conn.sent[2:] == [
        (key_retirement._EXPLAIN + key_retirement._heap_page(PART), blocks),
        (key_retirement._EXPLAIN + key_retirement._held(PART, key_retirement._IN_BLOCKS), blocks),
        (key_retirement._SETTINGS, ()),
        (
            (key_retirement._STEPPED, ("o", 1))
            if held
            else (key_retirement._CURSOR_BLOCK, ("o", 1, 40))
        ),
        ("COMMIT", ()),
    ]
    page = key_retirement._heap_page(PART)
    assert "FOR UPDATE SKIP LOCKED" in page and "ctid >= $2::tid AND ctid < $3::tid" in page


async def test_a_walk_ended_in_place_when_its_partition_is_in_the_claims_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> bool:
        sent.append((sql, args))
        return True

    monkeypatch.setattr(pg, "fetchval", fetchval)
    assert await key_retirement.walked_in_place(Retirement("o", 1, 40, 40, None, FILE))
    assert sent == [(key_retirement._SAME_FILE, ("o", FILE))]


def _key_conn(ns: str, held: list[Any], key_id: str = str(UUID(int=9))) -> _Conn:
    conn = _Conn(**{"SELECT (SELECT": PART})
    conn.answers[key_retirement._SETTINGS] = None  # set below, per read
    reads = iter(
        [
            {"ns": ns, "id": key_id, "held": "[]"},
            {"ns": ns, "id": key_id, "held": json.dumps(held)},
        ]
    )

    async def fetchrow(sql: str, *args: Any) -> Any:
        conn.sent.append((sql, args))
        assert sql == key_retirement._SETTINGS
        return next(reads)

    conn.fetchrow = fetchrow  # type: ignore[method-assign]
    return conn


@pytest.mark.parametrize("held", [[], [["n", str(UUID(int=5))]]])
async def test_a_key_page_hands_its_rows_back_through_set_config(
    monkeypatch: pytest.MonkeyPatch, held: list[Any]
) -> None:
    """The page's last key and its held rows come back as transaction settings, read after
    the measured statements; the cursor moves past the page only once none is held, and a
    held row's turn steps the retirement in place."""
    conn = _key_conn("n", held)
    _in_transactions(monkeypatch, conn)
    r = Retirement("o", 1, 0, None, ("m", UUID(int=1)), None)
    cost, rows = await key_retirement.key_page(r)
    assert cost == Cost(300, 6 * 8192)
    assert rows == [(ns, UUID(i)) for ns, i in held]
    statements = conn.statements()
    cursor = ["m", UUID(int=1)]
    page = ["o", 1, "n", UUID(int=9), *cursor]
    assert conn.sent[2:] == [
        (key_retirement._CLEAR_SETTINGS, ()),
        (key_retirement._EXPLAIN + key_retirement._key_page_end(PART, r.cursor), ("o", *cursor)),
        (key_retirement._SETTINGS, ()),
        (key_retirement._EXPLAIN + key_retirement._key_page(PART, r.cursor), tuple(page)),
        (
            key_retirement._EXPLAIN + key_retirement._held(PART, key_retirement._in_page(r.cursor)),
            tuple(page),
        ),
        (key_retirement._SETTINGS, ()),
        (
            (key_retirement._STEPPED, ("o", 1))
            if held
            else (key_retirement._KEY_CURSOR, ("o", 1, "n", UUID(int=9)))
        ),
        ("COMMIT", ()),
    ]
    assert "set_config('loom.retire_held'" in statements[6]


async def test_a_key_page_past_the_last_key_ends_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _key_conn("", [], key_id="")
    _in_transactions(monkeypatch, conn)
    cost, rows = await key_retirement.key_page(Retirement("o", 1, 0, None, None, None))
    assert rows is None and cost == Cost(100, 2 * 8192)
    assert key_retirement._KEY_CURSOR not in conn.statements()


async def test_a_page_whose_last_key_has_an_empty_namespace_is_still_a_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key id tells a page from the end of the pass: a namespace may be empty."""
    conn = _key_conn("", [])
    _in_transactions(monkeypatch, conn)
    _, rows = await key_retirement.key_page(Retirement("o", 1, 0, None, None, None))
    assert rows == []
    assert (key_retirement._KEY_CURSOR, ("o", 1, "", UUID(int=9))) in conn.sent


async def test_a_lock_wait_past_its_timeout_is_no_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the real fenced transaction, which answers the driver's lock timeout as an outage,
    a claim's and a held row's wait past their lock timeout raise `LockWaited`, and the
    transaction rolls back."""
    import asyncpg

    conn = _Conn(**{"UPDATE loom.content_key_retirements r": 3, "SELECT (SELECT": PART})
    conn.answers[election_fence._CHECK] = True

    class _Tx:
        async def start(self) -> None:
            conn.sent.append(("BEGIN", ()))

        async def commit(self) -> None:
            conn.sent.append(("COMMIT", ()))

        async def rollback(self) -> None:
            conn.sent.append(("ROLLBACK", ()))

    conn.transaction = _Tx  # type: ignore[attr-defined]
    conn.is_closed = lambda: False  # type: ignore[attr-defined]

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "connection", connection)
    waited = asyncpg.exceptions.LockNotAvailableError("canceling statement")
    conn.raises[key_retirement._LOCK_ALONE] = waited
    with pytest.raises(key_retirement.LockWaited):
        await key_retirement.claim("o", False)
    conn.raises = {key_retirement._EXPLAIN + key_retirement._lock_row(PART): waited}
    with pytest.raises(key_retirement.LockWaited):
        await key_retirement.rewrap_held(Retirement("o", 1, 0, None, None, None), KEY)
    assert [s for s in conn.statements() if s in ("BEGIN", "COMMIT", "ROLLBACK")] == [
        "BEGIN",
        "ROLLBACK",
        "BEGIN",
        "ROLLBACK",
    ]
    # Without the conversion the same wait is an outage.
    conn.raises = {key_retirement._LOCK_ALONE: waited}
    with pytest.raises(pg.PostgresUnavailableError):
        async with pg.transaction() as c:
            await c.execute(key_retirement._LOCK_ALONE, "o")


async def test_a_held_rows_wait_names_no_wrap_and_takes_no_advisory_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row's lock is waited for in a statement of its own that reads no wrap, under the
    row's lock timeout, then the row is re-wrapped; nothing in the key pass takes the org's
    content key lock, which inserts hold."""
    conn = _Conn(**{"SELECT (SELECT": PART})
    _in_transactions(monkeypatch, conn)
    await key_retirement.rewrap_held(Retirement("o", 1, 0, None, None, None), KEY)
    assert conn.sent[1:] == [
        ("SET LOCAL lock_timeout = '1s'", ()),
        (key_retirement._PARTITION, ("o",)),
        (key_retirement._EXPLAIN + key_retirement._lock_row(PART), ("o", *KEY)),
        (key_retirement._EXPLAIN + key_retirement._rewrap_row(PART), ("o", *KEY, 1)),
        ("COMMIT", ()),
    ]
    assert "content_key_wraps" not in key_retirement._lock_row(PART)
    for sql in (
        key_retirement._key_page(PART, None),
        key_retirement._held(PART, key_retirement._in_page(None)),
        key_retirement._lock_row(PART),
        key_retirement._rewrap_row(PART),
        key_retirement._KEY_CURSOR,
        key_retirement._STEPPED,
    ):
        assert "advisory" not in sql


def wraps_read_once(sql: str, gen: str, sources: str) -> None:
    """`sql`, a re-wrap statement, reads org $1's wraps of generation `gen` and the next in
    its first CTE, `w`, which Postgres runs once a statement, and nowhere else; its UPDATE
    reads `sources` and takes both keys and the new generation from `w`."""
    start = "WITH w AS MATERIALIZED ("
    assert sql.startswith(start)
    wraps, rest = sql[len(start) :].split(")", 1)
    assert wraps == (
        "SELECT o.key AS old_key, n.key AS new_key, n.generation AS new_generation "
        "FROM loom.content_key_wraps o, loom.content_key_wraps n "
        f"WHERE o.org = $1 AND o.generation = {gen} AND n.org = $1 AND n.generation = {gen} + 1"
    )
    assert "content_key_wraps" not in rest
    # The UPDATE starts after its last CTE, past a page's FOR UPDATE.
    update = sql[sql.index(") UPDATE ") + 2 :]
    assert f" FROM {sources} WHERE " in update
    for column in ("w.old_key", "w.new_key", "w.new_generation"):
        assert column in update


def test_each_partition_rewrap_reads_the_two_wraps_once_a_statement() -> None:
    """A heap page, a key page and a held row read the org's two wraps once, not once for
    each row they re-wrap, whatever plan Postgres gives the page."""
    wraps_read_once(key_retirement._heap_page(PART), "$4", "page, w")
    wraps_read_once(key_retirement._key_page(PART, None), "$2", "page, w")
    wraps_read_once(key_retirement._key_page(PART, KEY), "$2", "page, w")
    wraps_read_once(key_retirement._rewrap_row(PART), "$4", "w")


async def test_finishing_deletes_the_wrap_and_records_the_delete_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retirement row, then the wrap, then the wraps' delete count: the order an org's
    deletion and a wraps rewrite take them, so neither deadlocks with it."""
    conn = _Conn(
        **{"INSERT INTO loom.content_key_rewrites": 12, "SELECT 1 FROM loom.content_key_ret": 1}
    )
    _in_transactions(monkeypatch, conn)
    assert await key_retirement.finish(Retirement("o", 4, 0, None, None, None))
    assert conn.sent[1:] == [
        (key_retirement._HOLD_ROW, ("o", 4)),
        (key_retirement._DELETE_WRAP, ("o", 4)),
        (key_tables._COUNT_DELETE, (key_tables.WRAPS,)),
        (key_retirement._FINISHED, ("o", 4, 12)),
        ("COMMIT", ()),
    ]


async def test_a_finish_whose_row_no_longer_retires_its_generation_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org deletion since the turn read the retirement deleted its row, and one cancelled
    may have left a new row whose generation of that number holds live keys: no wrap goes,
    no delete is counted, and the pass counts no retirement."""
    conn = _Conn(**{"INSERT INTO loom.content_key_rewrites": 12})
    _in_transactions(monkeypatch, conn)
    assert not await key_retirement.finish(Retirement("o", 1, 0, None, None, None))
    assert conn.sent[1:] == [(key_retirement._HOLD_ROW, ("o", 1)), ("COMMIT", ())]

    async def key_page(r: Retirement) -> tuple[Cost, None]:
        return Cost(), None

    async def table_page(r: Retirement) -> key_retirement.TablePage:
        return key_retirement.TablePage(Cost())

    monkeypatch.setattr(key_retirement, "key_page", key_page)
    monkeypatch.setattr(key_retirement, "table_page", table_page)
    monkeypatch.setattr(content_key_retire, "_resume_at", 0.0)
    outcome = Counter[str]()
    await content_key_retire._step(Retirement("o", 1, 0, None, None, None), outcome, set())
    assert outcome["retired"] == 0


class _Store:
    """The retirement store the worker drives: `due` lists the orgs owed, oldest first, and
    `pages` maps an org to its retirement's pages left (heap pages, then key pages, which a
    walk runs only once a rewrite of its partition, of the orgs `rewritten`, moved rows);
    each call is recorded."""

    def __init__(self, due: list[str], pages: dict[str, tuple[int, int]]) -> None:
        self.due_orgs = due
        self.pages = dict(pages)
        self.claimed: dict[str, float] = {}
        self.calls: list[str] = []
        self.claim_waits = 0
        self.row_waits = 0
        self.failing: set[str] = set()
        self.clock = 0.0
        self.walked: dict[str, int] = {}
        self.rewritten: set[str] = set()

    async def due(self, interval: int, refused: list[str]) -> list[str]:
        return [o for o in self.due_orgs if o not in refused]

    async def heap_order(self, org: str) -> tuple[bool, Cost]:
        return self.pages[org][0] > 0, Cost()

    async def claim(self, org: str, heap: bool) -> bool:
        if self.claim_waits:
            self.claim_waits -= 1
            raise key_retirement.LockWaited("a lock wait past 50ms")
        if org in self.failing:
            raise pg.PostgresUnavailableError("Postgres did not answer")
        self.due_orgs.remove(org)
        self.claimed[org] = self.clock
        self.calls.append(f"claim {org}")
        return True

    async def next_in_progress(self, refused: list[str]) -> Retirement | None:
        orgs = sorted((t, o) for o, t in self.claimed.items() if o not in refused)
        if not orgs:
            return None
        org = orgs[0][1]
        walked = self.walked.get(org, 0)
        blocks = self.pages[org][0] + walked
        return Retirement(org, 1, walked, blocks or None, None, FILE if blocks else None)

    def _stepped(self, org: str, kind: str) -> None:
        self.clock += 1
        self.claimed[org] = self.clock
        self.calls.append(f"{kind} {org}")

    async def heap_page(self, r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
        if r.org in self.failing:
            raise pg.PostgresUnavailableError("Postgres did not answer")
        heap, keys = self.pages[r.org]
        self.pages[r.org] = (heap - 1, keys)
        self.walked[r.org] = self.walked.get(r.org, 0) + 1
        self._stepped(r.org, "heap")
        return Cost(wal=10), []

    async def walked_in_place(self, r: Retirement) -> bool:
        return r.org not in self.rewritten

    async def key_page(self, r: Retirement) -> tuple[Cost, list[tuple[str, UUID]] | None]:
        heap, keys = self.pages[r.org]
        if not keys:
            return Cost(), None
        self._stepped(r.org, "keys")
        if self.row_waits:
            return Cost(read=10), [KEY]
        self.pages[r.org] = (heap, keys - 1)
        return Cost(read=10), []

    async def rewrap_held(self, r: Retirement, key: tuple[str, UUID]) -> Cost:
        self.row_waits -= 1
        raise key_retirement.LockWaited("a lock wait past 1s")

    async def table_page(self, r: Retirement) -> key_retirement.TablePage:
        return key_retirement.TablePage(Cost())

    async def finish(self, r: Retirement) -> bool:
        del self.claimed[r.org]
        self.calls.append(f"finish {r.org}")
        return True


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from server.core import org_registry

    s = _Store(["big", "small"], {"big": (3, 1), "small": (0, 1)})
    for name in (
        "due",
        "heap_order",
        "claim",
        "next_in_progress",
        "heap_page",
        "walked_in_place",
        "key_page",
    ):
        monkeypatch.setattr(key_retirement, name, getattr(s, name))
    monkeypatch.setattr(key_retirement, "rewrap_held", s.rewrap_held)
    monkeypatch.setattr(key_retirement, "table_page", s.table_page)
    monkeypatch.setattr(key_retirement, "finish", s.finish)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    monkeypatch.setattr(content_key_retire, "_resume_at", 0.0)
    return s


async def _turns(store: _Store, refused: list[str] | None = None) -> Counter[str]:
    outcome: Counter[str] = Counter()
    skipped: set[str] = set()
    while await content_key_retire._turn(60, refused or [], outcome, skipped):
        pass
    return outcome


@pytest.mark.parametrize("rewritten", [False, True], ids=["in place", "rewritten"])
async def test_retirements_take_pages_in_turn_and_a_small_org_finishes_first(
    store: _Store, rewritten: bool
) -> None:
    """Both orgs are claimed in the first turn, oldest owed first; then each turn gives a
    page to the retirement whose last page is oldest, so the small org's key pass finishes
    while the large org walks its heap. A walk that ended in the file its claim read ends
    the retirement; one whose partition was rewritten meanwhile runs the key pass first."""
    if rewritten:
        store.rewritten = {"big"}
    outcome = await _turns(store)
    assert store.calls[:2] == ["claim big", "claim small"]
    assert store.calls[2:] == [
        "heap big",
        "keys small",
        "heap big",
        "finish small",
        "heap big",
        *(["keys big"] if rewritten else []),
        "finish big",
    ]
    assert outcome == Counter(claimed=2, heap_pages=3, key_pages=1 + rewritten, retired=2)


async def test_a_claim_that_waited_past_its_timeout_is_tried_in_the_next_pass(
    store: _Store,
) -> None:
    """A try holds the org's inserts back while it waits: the pass goes on with the others
    and tries the org again in the next pass, not the next turn."""
    store.claim_waits = 1
    outcome = await _turns(store)
    assert outcome == Counter(claimed=1, claims_waited=1, key_pages=1, retired=1)
    assert store.calls == ["claim small", "keys small", "finish small"]
    outcome = await _turns(store)
    assert outcome["claimed"] == 1 and outcome["retired"] == 1


async def test_an_org_its_claim_found_nothing_to_claim_is_tried_in_the_next_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim that finds its row gone, not due or with no wrap claims nothing, and a row
    with no wrap stays due: the pass leaves the org, so it does not count the org's blocks
    again before each of the other retirement's pages."""
    tried: list[str] = []

    async def claim(org: str, heap: bool) -> bool:
        tried.append(org)
        return False

    monkeypatch.setattr(key_retirement, "claim", claim)
    store.claimed["big"] = -1.0
    store.due_orgs = ["small"]
    outcome = await _turns(store)
    assert tried == ["small"]
    assert outcome == Counter(heap_pages=3, retired=1)


async def test_a_held_row_that_waited_past_its_timeout_leaves_the_cursor(
    store: _Store,
) -> None:
    store.pages = {"small": (0, 1)}
    store.due_orgs = ["small"]
    store.row_waits = 1
    outcome = Counter[str]()
    skipped: set[str] = set()
    assert await content_key_retire._turn(60, [], outcome, skipped)
    assert outcome == Counter(claimed=1, key_pages=1, rows_waited=1)
    # The pass leaves the org; the next pass reads the page again from the same cursor.
    assert not await content_key_retire._turn(60, [], outcome, skipped)
    assert await content_key_retire._turn(60, [], outcome, set())
    assert store.calls == ["claim small", "keys small", "keys small"]


async def test_a_refused_orgs_retirement_waits_in_place(store: _Store) -> None:
    outcome = await _turns(store, ["small"])
    assert "claim small" not in store.calls and outcome["retired"] == 1


async def test_a_stop_ends_the_pass_before_its_next_turn(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.workers import pass_context

    monkeypatch.setattr(pass_context, "stop_requested", lambda: True)
    with pytest.raises(pass_context.PassStopped):
        await content_key_retire._turn(60, [], Counter(), set())
    assert store.calls == []


async def test_one_orgs_failed_claim_or_page_leaves_the_others_their_turns(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim or a page that fails is noted and leaves its org to the next pass; the other
    orgs are claimed and retired in this one."""
    from server.workers import pass_context

    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    store.failing = {"big"}
    outcome = await _turns(store)
    assert store.calls == ["claim small", "keys small", "finish small"]
    assert outcome == Counter(claimed=1, key_pages=1, retired=1)
    assert noted == ["retire big"]
    # Claimed in an earlier pass, its heap page fails: the small org still finishes.
    store.claimed["big"] = -1.0
    store.due_orgs, store.calls, noted[:] = ["small"], [], []
    store.pages["small"] = (0, 1)
    outcome = await _turns(store)
    assert store.calls == ["claim small", "keys small", "finish small"]
    assert noted == ["retire big"]


async def test_an_ended_term_ends_the_pass(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ended(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
        raise election_fence.TermEnded("the term has ended")

    monkeypatch.setattr(key_retirement, "heap_page", ended)
    with pytest.raises(election_fence.TermEnded):
        await _turns(store)


async def test_claims_stop_at_the_turns_end(store: _Store) -> None:
    """A turn claims no org past `stop_at`, however many are due."""
    outcome: Counter[str] = Counter()
    assert await content_key_retire._turn(60, [], outcome, set(), stop_at=0.0)
    assert store.calls == [] and not outcome


async def test_a_pages_held_rows_stop_at_the_turns_end(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each held row can wait up to its lock timeout: a page's held rows stop at `stop_at`,
    and the next pass reads the page again."""
    clock = [0.0]
    rewrapped: list[tuple[str, UUID]] = []

    async def key_page(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
        return Cost(), [KEY] * 5

    async def rewrap_held(r: Retirement, key: tuple[str, UUID]) -> Cost:
        clock[0] += 1  # a wait just under the lock timeout
        rewrapped.append(key)
        return Cost()

    monkeypatch.setattr(key_retirement, "key_page", key_page)
    monkeypatch.setattr(key_retirement, "rewrap_held", rewrap_held)
    monkeypatch.setattr(content_key_retire, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    outcome: Counter[str] = Counter()
    r = Retirement("small", 1, 0, None, None, None)
    await content_key_retire._step(r, outcome, set(), stop_at=3.0)
    assert len(rewrapped) == 3 and outcome == Counter(key_pages=1)


async def test_a_heap_pages_held_rows_are_waited_for_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row a delete in flight holds is waited for alone after the heap page, as after a
    key page, and one whose wait timed out leaves the org to the next pass."""
    rewrapped: list[tuple[str, UUID]] = []

    async def heap_page(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
        return Cost(wal=10), [KEY, KEY]

    async def rewrap_held(r: Retirement, key: tuple[str, UUID]) -> Cost:
        rewrapped.append(key)
        if len(rewrapped) == 2:
            raise key_retirement.LockWaited("a lock wait past 1s")
        return Cost()

    monkeypatch.setattr(key_retirement, "heap_page", heap_page)
    monkeypatch.setattr(key_retirement, "rewrap_held", rewrap_held)
    monkeypatch.setattr(content_key_retire, "_resume_at", 0.0)
    outcome: Counter[str] = Counter()
    skipped: set[str] = set()
    await content_key_retire._step(Retirement("o", 1, 0, 40, None, FILE), outcome, skipped)
    assert rewrapped == [KEY, KEY] and skipped == {"o"}
    assert outcome == Counter(heap_pages=1, rows_waited=1)


async def test_a_key_pass_after_a_rewritten_walk_reads_the_file_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partition rewritten since the claim never goes back to the claim's file: once the
    key pass moved its cursor, a page does not read the file again."""
    pages: list[Retirement] = []

    async def walked_in_place(r: Retirement) -> bool:
        raise AssertionError("the file was read again")

    async def key_page(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
        pages.append(r)
        return Cost(), []

    monkeypatch.setattr(key_retirement, "walked_in_place", walked_in_place)
    monkeypatch.setattr(key_retirement, "key_page", key_page)
    monkeypatch.setattr(content_key_retire, "_resume_at", 0.0)
    outcome: Counter[str] = Counter()
    r = Retirement("o", 1, 40, 40, KEY, FILE)
    await content_key_retire._step(r, outcome, set())
    assert pages == [r] and outcome == Counter(key_pages=1)


async def test_no_claim_or_page_waits_for_the_pace_past_the_turns_end(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow pace can hold the next statement for minutes: a claim or a page whose wait
    would end at or past `stop_at` does not start, so the pass keeps its deadline."""

    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(content_key_retire, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(content_key_retire, "time", SimpleNamespace(monotonic=lambda: 1.0))
    monkeypatch.setattr(content_key_retire, "_resume_at", 3.0)
    outcome: Counter[str] = Counter()
    assert await content_key_retire._turn(60, [], outcome, set(), stop_at=3.0)
    r = Retirement("small", 1, 0, None, None, None)
    await content_key_retire._step(r, outcome, set(), stop_at=3.0)
    assert slept == [] and store.calls == [] and not outcome


@pytest.mark.parametrize(("cell", "unexported"), [(False, False), (True, False), (True, True)])
async def test_an_unread_registry_exports_the_gauges_over_every_org(
    monkeypatch: pytest.MonkeyPatch, cell: bool, unexported: bool
) -> None:
    """An unread registry names no suspended org: the gauges count every org's work rather
    than go stale. A cell's failed read raises, and also fails the pass, with the registry's
    error even when the gauges cannot be read either."""
    from server.core import org_registry
    from server.core.errors import BackendUnavailableError

    exports: list[list[str]] = []

    async def refused() -> list[str] | None:
        if cell:
            raise BackendUnavailableError("this cell cannot read its org registry")
        return None

    async def export(interval: int, refused: list[str]) -> None:
        exports.append(refused)
        if unexported:
            raise pg.PostgresUnavailableError("Postgres did not answer")

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(content_key_retire, "_export", export)
    if cell:
        with pytest.raises(BackendUnavailableError, match="org registry"):
            await content_key_retire.run_pass()
    else:
        assert await content_key_retire.run_pass() == {}
    assert exports == [[]]


async def test_a_retirement_the_registry_refuses_leaves_the_others_their_turns(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`takes_work` can refuse an org the picks' SQL admits, one a required registry lacks:
    its retirement, whose last page is oldest, waits in place, and the others take turns."""
    from server.core import org_registry

    store.claimed["big"] = -1.0
    store.due_orgs = ["small"]
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "big")
    outcome = await _turns(store)
    assert store.calls == ["claim small", "keys small", "finish small"]
    assert outcome == Counter(claimed=1, key_pages=1, retired=1)


async def test_the_pace_holds_the_next_statement_to_the_slower_of_the_two_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measured WAL over the WAL pace, measured reads over the read pace: the next page
    starts no sooner than the larger, from when the work started."""
    from server.settings import settings

    monkeypatch.setattr(settings, "pg_content_key_rewrap_wal_bytes_per_second", 1000)
    monkeypatch.setattr(settings, "pg_content_key_rewrap_read_bytes_per_second", 4000)
    content_key_retire._spent(Cost(wal=2000, read=4000), 10.0)
    assert content_key_retire._resume_at == 12.0
    content_key_retire._spent(Cost(wal=1000, read=12000), 10.0)
    assert content_key_retire._resume_at == 13.0
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(content_key_retire, "time", SimpleNamespace(monotonic=lambda: 11.5))
    monkeypatch.setattr(content_key_retire, "asyncio", SimpleNamespace(sleep=sleep))
    assert await content_key_retire._paced() == 11.5
    assert slept == [1.5]
    content_key_retire._spent(Cost(), 0.0)


async def test_a_long_pass_exports_its_readings_each_export_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass turns for up to 80% of its deadline, longer than two export periods: the
    gauges are read again each period, so no reading ages out while the pass turns."""
    from server.core import org_registry
    from server.settings import settings

    clock = [0.0]
    exports: list[float] = []

    async def refused() -> list[str]:
        return []

    async def export(interval: int, refused: list[str]) -> None:
        exports.append(clock[0])

    async def turn(
        interval: int, refused: list[str], outcome: Counter[str], skipped: Any, stop_at: float
    ) -> bool:
        clock[0] += 25
        outcome["heap_pages"] += 1
        return clock[0] < 200

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(content_key_retire, "_export", export)
    monkeypatch.setattr(content_key_retire, "_turn", turn)
    monkeypatch.setattr(content_key_retire, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(settings, "otel_metrics_export_interval_s", 60)
    await content_key_retire.run_pass()
    assert exports == [0.0, 75.0, 150.0]


async def test_the_export_splits_the_suspended_orgs_from_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A suspended org's work counts apart from what the worker takes; a deleting org's in
    neither."""
    from server.core import org_registry
    from server.observability import pg_pipeline

    asked: list[tuple[Any, ...]] = []

    async def overdue_s(interval: int, orgs: list[str] | None, left_out: list[str]) -> float:
        asked.append((interval, orgs, left_out))
        return 5.0 if orgs is None else 7.0

    readings: list[tuple[float, float]] = []
    monkeypatch.setattr(key_retirement, "overdue_s", overdue_s)
    monkeypatch.setattr(org_registry, "retired", lambda org: org == "deleting")
    monkeypatch.setattr(pg_pipeline, "set_content_keys", lambda a, b: readings.append((a, b)))
    await content_key_retire._export(60, ["deleting", "suspended"])
    assert asked == [(60, None, ["deleting", "suspended"]), (60, ["suspended"], [])]
    assert readings == [(5.0, 7.0)]
    asked.clear()
    await content_key_retire._export(60, [])
    assert asked == [(60, None, [])] and readings[-1] == (5.0, 0.0)


def test_the_overdue_reading_counts_each_kind_of_owed_work() -> None:
    overdue = key_retirement._OVERDUE
    # Each arm by the predicate of a partial index of the worker's picks.
    assert "SELECT claimed_at AS since" in overdue and "WHERE retiring IS NOT NULL\n" in overdue
    assert "greatest(owed_since, claimed_at + make_interval(secs => $1))" in overdue
    assert "WHERE owed_since IS NOT NULL AND retiring IS NULL\n" in overdue
    assert "org <> ALL($3::text[])" in overdue
    assert "FROM loom.content_key_rewrites WHERE $4 AND owed_since IS NOT NULL" in overdue


class _RewriteSession:
    """A rewrite's dedicated session: its count read, its statements, and whether VACUUM
    FULL's lock request times out (`busy`), its copy does (`copy`), the timeout fires with
    the table in a new file (`committed`), or it skips the table, leaving its file in place
    (`refused`)."""

    def __init__(self, ran: str, may_vacuum: bool = True) -> None:
        self.ran = ran
        self.may_vacuum = may_vacuum
        self.filenode = 100
        self.sent: list[str] = []
        self.opened: list[dict[str, Any]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.sent.append(sql)
        assert sql == key_tables._COUNTED
        return {"deletes": 4, "read_at": datetime(2026, 1, 1)}

    async def fetchval(self, sql: str, *args: Any) -> int | bool:
        self.sent.append(sql)
        if sql == key_tables._MAY_VACUUM:
            return self.may_vacuum
        assert sql == key_tables._FILENODE
        return self.filenode

    async def execute(self, sql: str, *args: Any) -> None:
        import asyncpg

        self.sent.append(sql)
        if sql.startswith("VACUUM") and self.ran == "busy":
            raise asyncpg.exceptions.LockNotAvailableError("canceling statement")
        if sql.startswith("VACUUM") and self.ran == "copy":
            raise asyncpg.exceptions.QueryCanceledError("canceling statement")
        if sql.startswith("VACUUM") and self.ran == "committed":
            self.filenode += 1
            raise asyncpg.exceptions.QueryCanceledError("canceling statement")
        if sql.startswith("VACUUM") and self.ran == "rewritten":
            self.filenode += 1


def _rewrite_on(monkeypatch: pytest.MonkeyPatch, session: _RewriteSession) -> None:
    """Route the pool's reads and the dedicated session to `session`, which notes where the
    dedicated session opens."""

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[_RewriteSession]:
        session.sent.append("dedicated")
        session.opened.append(kw)
        yield session

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "fetchval", session.fetchval)
    monkeypatch.setattr(pg, "fetchrow", session.fetchrow)


@pytest.mark.parametrize("table", [*key_tables.TABLES, key_tables.STATISTICS])
@pytest.mark.parametrize("ran", ["rewritten", "busy", "copy", "committed", "refused"])
async def test_a_key_tables_rewrite_runs_under_a_short_lock_timeout_and_a_local_commit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, table: str, ran: str
) -> None:
    """After the wait for older snapshots (a logical slot's catalog horizon too before the
    statistics catalog's), `VACUUM FULL` under a 50 ms lock timeout and a local commit on a
    session that closes after it, and for a key table a 150 ms statement timeout that bounds
    its copy, which the catalog's one rewrite has not; a timeout, the one that finds the
    table in a new file too, or a skip that left the table's file in place leaves the count
    owed, and a finished rewrite records it in a transaction of its own (with the wraps'
    cleared generations). A cancelled catalog rewrite logs no statement timeout."""
    import logging

    from server.core import content_keys

    caplog.set_level(logging.INFO, logger=key_tables.__name__)
    session = _RewriteSession(ran)
    waited: list[tuple[Any, str, bool]] = []

    async def wait(conn: Any, waiter: str, *, catalog: bool, until: float) -> bool:
        waited.append((conn, waiter, catalog))
        session.sent.append("wait")
        return True

    recorded = _Conn()
    _in_transactions(monkeypatch, recorded)
    _rewrite_on(monkeypatch, session)
    monkeypatch.setattr(content_keys, "wait_for_older_snapshots", wait)
    outcome = "busy" if ran in ("copy", "committed") else ran
    assert await key_tables.rewrite(table) == outcome
    timeout_ms = 0 if table == key_tables.STATISTICS else 150
    assert session.opened == [{"statement_timeout_ms": timeout_ms}]
    if ran in ("copy", "committed"):
        cancelled = (
            f"the rewrite of {table} was cancelled"
            if timeout_ms == 0
            else f"the copy of {table} ran past 150ms"
        )
        assert cancelled in caplog.text
    # The checks and the wait read on the pool; the dedicated session opens for the rewrite.
    assert session.sent == [
        key_tables._MAY_VACUUM,
        key_tables._COUNTED,
        "wait",
        "dedicated",
        "SET lock_timeout = '50ms'",
        "SET synchronous_commit = local",
        key_tables._FILENODE,
        f"VACUUM FULL {table}",
        *([] if outcome == "busy" else [key_tables._FILENODE]),
    ]
    assert waited == [(pg, f"the rewrite of {table}", table == key_tables.STATISTICS)]
    if outcome != "rewritten":
        assert recorded.sent == []
        return
    covered = [(key_tables._COVERED, (table, 4, datetime(2026, 1, 1)))]
    cleared = [(key_tables._CLEARED, (4,))] if table == key_tables.WRAPS else []
    # The retirement rows before the count, as an org's deletion takes them.
    assert recorded.sent == [("BEGIN", ()), *cleared, *covered, ("COMMIT", ())]


async def test_a_rewrite_whose_wait_outlasts_its_bound_runs_no_vacuum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older snapshot still there at `until` answers "waiting": no dedicated session is
    taken, nothing is vacuumed or recorded, and the next pass waits again."""
    from server.core import content_keys

    session = _RewriteSession("rewritten")
    bounds: list[float] = []

    async def wait(conn: Any, waiter: str, *, catalog: bool, until: float) -> bool:
        bounds.append(until)
        return False

    _rewrite_on(monkeypatch, session)
    monkeypatch.setattr(content_keys, "wait_for_older_snapshots", wait)
    assert await key_tables.rewrite(key_tables.STATISTICS, until=12.5) == "waiting"
    assert session.sent == [key_tables._MAY_VACUUM, key_tables._COUNTED] and bounds == [12.5]


async def test_a_table_the_role_may_not_vacuum_is_refused_before_any_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres's rule, read first: a role that owns neither the table nor, for a table no
    other database shares, the database, and from Postgres 17 has no MAINTAIN on it, is
    refused without a wait for older snapshots."""
    session = _RewriteSession("refused", may_vacuum=False)
    _rewrite_on(monkeypatch, session)
    assert await key_tables.rewrite(key_tables.STATISTICS) == "refused"
    assert session.sent == [key_tables._MAY_VACUUM]
    rule = key_tables._MAY_VACUUM
    assert "pg_has_role(c.relowner, 'USAGE')" in rule
    assert "(NOT c.relisshared AND pg_has_role(d.datdba, 'USAGE'))" in rule
    assert "170000\n            THEN has_table_privilege(c.oid, 'MAINTAIN')" in rule


async def test_the_snapshot_wait_gives_up_at_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A holder still there at `until` ends the wait with False; with no bound the wait goes
    on until none is left."""
    from server.core import content_keys

    answers = [[{"holder": "session 7 of loom"}], []]
    slept: list[float] = []

    class Conn:
        async def fetchval(self, sql: str, *args: Any) -> str:
            return "100"

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
            return answers.pop(0) if answers else [{"holder": "session 7 of loom"}]

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(content_keys.asyncio, "sleep", sleep)
    assert await content_keys.wait_for_older_snapshots(Conn(), "a table")
    assert slept == [1]
    assert not await content_keys.wait_for_older_snapshots(Conn(), "a table", until=0.0)
    assert slept == [1]


async def test_a_refused_rewrite_warns_once_a_process_for_each_table(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Tried each pass, a table's refused rewrite warns the first time and logs at info
    after it: the alert and the `refused` count go on naming it. Another table's first
    refusal warns too."""
    import logging

    from server.core import content_keys

    async def wait(conn: Any, waiter: str, *, catalog: bool, until: float) -> bool:
        return True

    _rewrite_on(monkeypatch, _RewriteSession("refused"))
    monkeypatch.setattr(content_keys, "wait_for_older_snapshots", wait)
    monkeypatch.setattr(key_tables, "_refusal_warned", set())
    caplog.set_level(logging.INFO, logger=key_tables.__name__)
    for table in [key_tables.STATISTICS] * 3 + [key_tables.WRAPS]:
        assert await key_tables.rewrite(table) == "refused"
    levels = [(r.args[0], r.levelname) for r in caplog.records if "may not rewrite" in r.message]
    assert levels == [
        (key_tables.STATISTICS, "WARNING"),
        (key_tables.STATISTICS, "INFO"),
        (key_tables.STATISTICS, "INFO"),
        (key_tables.WRAPS, "WARNING"),
    ]


async def test_only_a_catalog_rewrite_waits_for_a_logical_slots_catalog_horizon() -> None:
    """A logical slot keeps a system catalog's dead rows back to its `catalog_xmin`, which a
    user table's `VACUUM FULL` does not read: the wait asks for it before a catalog's
    rewrite alone."""
    from server.core import content_keys

    asked: list[tuple[Any, ...]] = []

    class Conn:
        async def fetchval(self, sql: str, *args: Any) -> str:
            return "100"

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
            asked.append(args)
            return []

    await content_keys.wait_for_older_snapshots(Conn(), "a catalog", catalog=True)
    await content_keys.wait_for_older_snapshots(Conn(), "a table")
    assert asked == [("100", True), ("100", False)]
    slots = "WHERE age(xmin) > age($1::xid) OR ($2 AND age(catalog_xmin) > age($1::xid))"
    assert slots in content_keys._OLDER_SNAPSHOTS


async def test_the_owed_tables_include_the_statistics_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        asked.append((sql, args))
        return [{"relation": key_tables.STATISTICS}]

    monkeypatch.setattr(pg, "fetch", fetch)
    assert await key_tables.owed() == [key_tables.STATISTICS]
    assert asked == [(key_tables._OWED, ([*key_tables.TABLES, key_tables.STATISTICS],))]


def test_a_finished_rewrite_clears_what_it_covered_and_keeps_what_came_after() -> None:
    covered = key_tables._COVERED
    assert "covered = GREATEST(covered, $2)" in covered
    assert "THEN NULL ELSE $3::timestamptz END" in covered
    cleared = key_tables._CLEARED
    assert "r.wrap_deleted_seq <= $1 AND r.cleared_through < o.oldest - 1" in cleared


async def test_the_key_tables_worker_rewrites_each_owed_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.workers import key_tables_rewrite
    from server.workers import pass_context

    ran = {key_tables.WRAPS: "rewritten", key_tables.ANSWER_KEYS: "busy"}
    ran[key_tables.STATISTICS] = "refused"
    rewritten: list[str] = []
    idle: list[bool] = []

    async def owed() -> list[str]:
        return list(ran)

    async def rewrite(table: str, *, until: float) -> str:
        rewritten.append(table)
        if ran[table] == "fails":
            raise pg.PostgresUnavailableError("Postgres did not answer")
        return ran[table]

    noted: list[str] = []
    monkeypatch.setattr(key_tables, "owed", owed)
    monkeypatch.setattr(key_tables, "rewrite", rewrite)
    monkeypatch.setattr(pass_context, "mark_idle", lambda: idle.append(True))
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    outcome = await key_tables_rewrite.run_pass()
    assert rewritten == list(ran)
    assert outcome == {"rewritten": 1, "busy": 1, "refused": 1} and idle == []
    # A table whose rewrite fails is noted, and the tables after it are rewritten.
    ran[key_tables.ANSWER_KEYS] = "fails"
    rewritten.clear()
    outcome = await key_tables_rewrite.run_pass()
    assert rewritten == list(ran) and noted == [f"rewrite {key_tables.ANSWER_KEYS}"]
    assert outcome == {"rewritten": 1, "refused": 1}
    # An ended term ends the pass.
    ended = election_fence.TermEnded("the term has ended")

    async def ending(table: str, *, until: float) -> str:
        raise ended

    monkeypatch.setattr(key_tables, "rewrite", ending)
    with pytest.raises(election_fence.TermEnded):
        await key_tables_rewrite.run_pass()


async def test_keys_retired_is_none_under_clickhouse_alone_and_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`erasure.status` asks Postgres only under its authority, and once the saga
    completed."""
    import inspect

    from server.erasure.app import handlers

    body = inspect.getsource(handlers._erasure_status)
    assert (
        'if pg.enabled() and out.status == "completed":\n'
        "        out.keys_retired = await _keys_retired(" in body
    )
    from server.erasure.store import pg_ledger

    sql = pg_ledger._KEYS_RETIRED
    assert "CASE WHEN l.key_generation IS NOT NULL AND r.org IS NULL THEN NULL" in sql
    assert "l.key_generation IS NULL OR l.key_generation <= r.cleared_through" in sql
    assert "l.answer_key_seq IS NULL OR l.answer_key_seq <= coalesce(a.covered, 0)" in sql
    assert "l.requested_at >= s.owed_since" in sql
    assert f"s ON s.relation = '{key_tables.STATISTICS}'" in sql


async def test_a_postgres_failure_leaves_keys_retired_unread_and_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status row comes from ClickHouse's ledger: a failed Postgres read answers null,
    noted on the request, and the status answers."""
    from server.erasure.app import handlers
    from server.erasure.store import pg_ledger
    from server.observability import degradations

    async def broken(org: str, erasure_id: str) -> bool | None:
        raise ConnectionError("Postgres is away")

    monkeypatch.setattr(pg_ledger, "keys_retired", broken)
    degradations.begin()
    assert await handlers._keys_retired("o", str(UUID(int=1))) is None
    assert any("keys_retired_unread" in n for n in degradations.current())

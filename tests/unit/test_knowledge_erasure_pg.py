"""The `pg_knowledge.delete` erasure step's own logic: the retry after a deadlock, the
user scope's namespace locks, and the wait for an earlier run's publishers."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import asyncpg
import pytest

from server.core import ch, content_keys, pg
from server.erasure.store import steps_pg
from server.settings import settings


def test_a_deadlocked_run_runs_again_and_waits_for_what_it_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[int] = []
    waited: list[list[float]] = []

    async def _once(org: str, namespaces: Any, user_id: Any) -> tuple[int, list[float]]:
        runs.append(1)
        if len(runs) == 1:
            raise asyncpg.exceptions.DeadlockDetectedError("deadlock detected")
        return 3, [2.5]

    async def _wait(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(steps_pg, "_erase_knowledge_once", _once)
    monkeypatch.setattr(pg, "wait_out", _wait)
    assert asyncio.run(steps_pg._erase_knowledge("o", ["ns"], None)) == 3
    assert len(runs) == 2 and waited == [[2.5]]


class _Conn:
    """Answers the namespace reads of a user's scope in turn, and records locks."""

    def __init__(self, scopes: list[set[str]], quiet_left: float | None = None) -> None:
        self.scopes, self.locked, self.quiet_left = scopes, [], quiet_left
        self.reads: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        return [{"namespace": n} for n in sorted(self.scopes.pop(0))]

    async def execute(self, sql: str, *args: Any) -> None:
        assert "pg_advisory_xact_lock(" in sql
        self.locked.append(args[1])

    async def fetchval(self, sql: str, *args: Any) -> float | None:
        self.reads.append((sql, args))
        return self.quiet_left


def test_a_user_scope_locks_each_namespace_it_reaches_until_it_reaches_no_more() -> None:
    """A commit landed while the first namespaces were locked put the user's document in
    another: that one is locked too, and the read repeats until nothing new turns up."""
    conn = _Conn([{"b", "d"}, {"a", "b", "d"}, {"a", "b", "d"}])
    asyncio.run(steps_pg._lock_user_knowledge(conn, "o", "alice"))
    assert conn.locked == ["b", "d", "a"]


@pytest.mark.parametrize(("left", "expected"), [(None, []), (30.0, [30.0])])
def test_an_earlier_run_that_stopped_before_its_wait_is_waited_for(
    monkeypatch: pytest.MonkeyPatch, left: float | None, expected: list[float]
) -> None:
    """Its evidence holds when its publishers go quiet, the insert bound included, which
    `pg.wait_out` adds again."""
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 5.0)
    conn = _Conn([], quiet_left=None if left is None else left + 5.0)
    assert (
        asyncio.run(steps_pg._earlier_run(conn, "o", ["ns"], "loom.erased_documents")) == expected
    )
    sql, args = conn.reads[0]
    assert "loom.erased_documents" in sql and args == ("o", ["ns"])
    asyncio.run(
        steps_pg._earlier_run(conn, "o", None, "loom.erased_documents")
    )  # a user's: the org's
    assert conn.reads[1][1] == ("o",)


def test_the_evidence_read_pages_each_namespace_by_its_key_and_reads_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never the whole scope in memory: each namespace in pages along the table's key
    (source URI, then id), the next after the last key; a user's scope first reads the
    namespaces holding the user's rows."""
    monkeypatch.setattr(settings, "pg_erasure_evidence_page_rows", 2)
    asked: list[tuple[str, str, str, bool]] = []
    answers = {
        "a": [
            [{"source_uri": "u1", "id": "1"}, {"source_uri": "u2", "id": "2"}],
            [{"source_uri": "u3", "id": "3"}],
        ],
        "b": [[]],
    }

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
            if "SELECT DISTINCT namespace" in sql:
                return [{"namespace": "a"}, {"namespace": "b"}]
            asked.append((params["ns"], params["uri"], params["id"], ch.sequential_reads_active()))
            assert "namespace = {ns:String}" in sql and "ORDER BY source_uri, id" in sql
            return answers[params["ns"]].pop(0)

    async def collect(namespaces: Any, user: Any) -> list[list[tuple[str, str, str]]]:
        return [p async for p in steps_pg.documents_in_clickhouse("o", namespaces, user, ch=_CH())]

    got = asyncio.run(collect(None, "alice"))
    assert got == [[("a", "u1", "1"), ("a", "u2", "2")], [("a", "u3", "3")]]
    assert asked == [("a", "", "", True), ("a", "u2", "2", True), ("b", "", "", True)]


def test_a_namespace_scope_pages_each_named_namespace_with_a_bound_the_key_analysis_uses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No namespace read first; each named one is paged, and the plain `source_uri >=`
    bound (which the key analysis uses, unlike the tuple) is in every page's statement."""
    monkeypatch.setattr(settings, "pg_erasure_evidence_page_rows", 5)
    seen: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
            assert "SELECT DISTINCT namespace" not in sql
            assert "source_uri >= {uri:String}" in sql and "user_id" not in sql
            seen.append(params["ns"])
            return [{"source_uri": "u", "id": params["ns"]}]

    async def collect() -> list[list[tuple[str, str, str]]]:
        return [p async for p in steps_pg.documents_in_clickhouse("o", ["b", "a"], None, ch=_CH())]

    assert asyncio.run(collect()) == [[("a", "u", "a")], [("b", "u", "b")]]
    assert seen == ["a", "b"]


def _doc_id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


@pytest.mark.parametrize("in_statement", [True, False])
def test_the_evidence_read_under_a_filter_by_address_names_no_id_at_an_address_it_keeps(
    monkeypatch: pytest.MonkeyPatch, in_statement: bool
) -> None:
    """A filter that keeps documents by address carries no hash, so it gives the read of
    the scope's document ids no predicate of its own. The read leaves out every version
    at an address the filter keeps: in its statement where the kept addresses of the
    namespace fit one filter's parameters, and otherwise from each page it read, whose
    last key is the next page's cursor whether the filter keeps it or not. The same
    address in another namespace is not kept."""
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import mutations
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    stored = [
        ("legal", "doc://a", 1, "2026-01-05"),
        # Two versions of one kept document, in two partitions: no insert merges them.
        ("legal", "doc://kept-1", 2, "2025-12-05"),
        ("legal", "doc://kept-1", 3, "2026-01-05"),
        ("legal", "doc://kept-2", 4, "2026-01-05"),
        ("legal", "doc://z", 5, "2026-01-05"),
        ("open", "doc://kept-1", 6, "2026-01-05"),
    ]
    values = ", ".join(
        f"('o', '{ns}', '{uri}', '{_doc_id(n)}', {n}, '{day} 00:00:00')"
        for ns, uri, n, day in stored
    )
    sent: list[str] = []

    class _Recorded(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    local = _Recorded(
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, doc_id, version, ingested_at) "
        f"VALUES {values}",
    )
    monkeypatch.setattr(settings, "pg_erasure_evidence_page_rows", 2)
    if not in_statement:
        monkeypatch.setattr(steps_pg, "HELD_PARAMS", 0)
    kept = DocFilter(
        mode="exclude",
        docs=(("legal", "doc://kept-1"), ("legal", "doc://kept-2")),
        namespaces=("legal",),
        by_address=True,
    )

    async def collect() -> list[tuple[str, str, str]]:
        read = steps_pg.documents_in_clickhouse("o", ["legal", "open"], None, ch=local)
        with mutations.doc_filter_scope(kept):
            return [row async for page in read for row in page]

    assert asyncio.run(collect()) == [
        ("legal", "doc://a", _doc_id(1)),
        ("legal", "doc://z", _doc_id(5)),
        ("open", "doc://kept-1", _doc_id(6)),
    ]
    in_legal = [sql for sql in sent if "source_uri NOT IN {kept:Array(String)}" in sql]
    # In the statement: the two unkept versions fill one page, and a second ends the
    # namespace. In the process: three pages, the second of kept versions alone.
    assert (len(in_legal), len(sent)) == ((2, 3) if in_statement else (0, 4))


def test_the_erasure_reads_each_named_namespace_once_with_an_idle_limit_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scope naming a namespace twice is read for evidence once, in a transaction whose
    idle limit covers that read."""
    read: list[Any] = []
    executed: list[str] = []

    class _ErasureConn:
        async def execute(self, sql: str, *args: Any) -> None:
            executed.append(sql)

        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []

        async def fetchval(self, sql: str, *args: Any) -> int | None:
            # A count always answers, 0 when nothing matched (the jobs deleted).
            return 0 if "count(*)" in sql else None

        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            yield

    conn = _ErasureConn()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> Any:
        yield conn

    async def evidence(org: str, namespaces: Any, user_id: Any, **_: Any) -> Any:
        read.append(namespaces)
        for page in ():
            yield page

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "documents_in_clickhouse", evidence)
    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: 1234)
    asyncio.run(steps_pg._erase_knowledge_once("o", ["a", "a"], None))
    assert read == [["a"]]
    assert "SET LOCAL idle_in_transaction_session_timeout = 1234" in executed


@pytest.mark.parametrize(
    ("read_s", "write_s", "reads", "writes", "expected"),
    [
        # Three attempts of each call (30 s reads, 60 s inserts), and 10 s each.
        (30.0, 60.0, 1, 0, 100_000),
        (30.0, 60.0, 2, 1, 390_000),
        (0.0, 60.0, 0, 1, 190_000),  # an unbounded class the run does not use
        (0.0, 60.0, 2, 1, 0),  # reads unbounded: no idle limit
        (30.0, 0.0, 2, 1, 0),  # inserts unbounded: no idle limit
        (1.0, 1.0, 1, 0, 20_000),  # never below the pool's own limit
    ],
)
def test_the_idle_limit_covers_every_attempt_of_each_read_and_insert(
    monkeypatch: pytest.MonkeyPatch,
    read_s: float,
    write_s: float,
    reads: int,
    writes: int,
    expected: int,
) -> None:
    monkeypatch.setattr(ch, "class_timeout_s", lambda cls: {"read": read_s, "write": write_s}[cls])
    monkeypatch.setattr(settings, "ch_replica_bound_retries", 2)
    monkeypatch.setattr(pg, "idle_timeout_ms", lambda: "20000")
    assert pg.idle_across_ch_ms(reads=reads, writes=writes) == expected


def test_the_idle_limit_covers_every_attempt_of_each_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a DDL statement's attempts (the authority mover's lock of a user) are left
    out of the idle limit, or an unbounded DDL class still gives one."""
    timeouts = {"read": 30.0, "write": 60.0, "ddl": 300.0}
    monkeypatch.setattr(ch, "class_timeout_s", lambda cls: timeouts[cls])
    monkeypatch.setattr(settings, "ch_replica_bound_retries", 2)
    monkeypatch.setattr(pg, "idle_timeout_ms", lambda: "20000")
    # Three attempts of the read (30 s) and of the DDL (300 s), and 10 s each.
    assert pg.idle_across_ch_ms(reads=1, ddls=1) == 100_000 + 910_000
    timeouts["ddl"] = 0.0
    assert pg.idle_across_ch_ms(reads=1, ddls=1) == 0
    assert pg.idle_across_ch_ms(reads=1) == 100_000


def test_the_knowledge_erasure_deletes_the_scope_s_dataset_catalog_rows_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The catalog rows go after the jobs, in the same transaction, and count toward what
    the step removed."""
    deleted: list[str] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            return None

        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []

        async def fetchval(self, sql: str, *args: Any) -> int | None:
            for table in ("loom.knowledge_jobs", "loom.knowledge_datasets"):
                if f"DELETE FROM {table}" in sql:
                    deleted.append(table)
                    return 2 if table.endswith("datasets") else 1
            return 0 if "count(*)" in sql else None

        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> Any:
        yield _Conn()

    async def evidence(*a: Any, **k: Any) -> Any:
        for page in ():
            yield page

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "documents_in_clickhouse", evidence)
    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: 1)
    removed, _ = asyncio.run(steps_pg._erase_knowledge_once("o", ["a"], None))
    assert deleted == ["loom.knowledge_jobs", "loom.knowledge_datasets"] and removed == 3


def test_the_knowledge_erasure_deletes_unheld_keys_under_their_namespaces_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's erasure deletes the key of each source whose rows it removed, and of each
    source ClickHouse alone holds whose key no row holds, in the rows' transaction, then
    marks the saga and counts the delete on the key partition, so its rewrite runs. A key
    goes only under its namespace's lock: a namespace the scope reaches only through
    ClickHouse is locked first, and only when it holds such a key."""
    from server.knowledge.domain.sealed_documents import DROP_KEYS, UNHELD_KEYS

    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _KeyConn:
        async def execute(self, sql: str, *args: Any) -> str:
            sent.append((sql, args))
            return ""

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append((sql, args))
            if "SELECT namespace FROM loom.knowledge_heads" in sql:  # the user's namespaces
                return [{"namespace": "a"}]
            if "DELETE FROM loom.knowledge_deliveries" in sql:
                return [{"namespace": "a", "source_uri": "u1", "doc_id": "d0", "left_s": 0.0}]
            if "DELETE FROM loom.knowledge_heads" in sql:
                return [{"namespace": "a", "source_uri": "u1", "doc_id": "d1", "live": True}]
            if sql == UNHELD_KEYS:  # of ClickHouse's page, only u3 in b
                assert args == ("o", ["a", "b", "c"], ["u2", "u3", "u4"])
                return [{"namespace": "b", "uri": "u3"}]
            return []

        async def fetchval(self, sql: str, *args: Any) -> int | None:
            if sql == DROP_KEYS:  # one key gone, with its source's published copies
                sent.append((sql, args))
                return 1
            return 0 if "count(*)" in sql else None

        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> Any:
        yield _KeyConn()

    async def in_clickhouse(*_a: Any, **_k: Any) -> Any:
        yield [("a", "u2", "d2"), ("b", "u3", "d3"), ("c", "u4", "d4")]

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "documents_in_clickhouse", in_clickhouse)
    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: 1)
    asyncio.run(steps_pg._erase_knowledge_once("o", None, "alice"))
    locks = [a[1] for s, a in sent if "pg_advisory_xact_lock(" in s]
    drops = [(i, a) for i, (s, a) in enumerate(sent) if s == DROP_KEYS]
    assert locks == ["a", "b"]  # never c, whose sources hold no unheld key
    assert [a for _, a in drops] == [("o", ["a"], ["u1"]), ("o", ["b"], ["u3"])]
    # After the rows' deletes, and the second after b's lock.
    deleted = max(i for i, (s, _) in enumerate(sent) if s.startswith("DELETE FROM loom.knowledge"))
    b_lock = next(
        i for i, (s, a) in enumerate(sent) if "pg_advisory_xact_lock(" in s and a[1] == "b"
    )
    assert deleted < drops[0][0] and b_lock < drops[1][0]
    # Last, the org marked owed a retirement, its row held only to the commit.
    assert sent[-1] == (content_keys._MARK, ("o", []))

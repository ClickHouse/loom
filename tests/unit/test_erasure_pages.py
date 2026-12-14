"""An erasure's Postgres step removes its scope in pages of at most
`pg_erasure_page_rows` heads and revisions, a user's dependents in the page with the
rows that fed them. Each id counts its head and its revisions."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_pg
from server.settings import settings


def test_the_cut_is_the_longest_prefix_within_the_limit() -> None:
    candidates = [("a", 1), ("b", 5), ("c", 1)]
    assert steps_pg._within(candidates, 4) == ["a"]
    assert steps_pg._within(candidates, 8) == ["a", "b"]
    assert steps_pg._within(candidates, 100) == ["a", "b", "c"]
    assert steps_pg._within([], 4) == []


def test_a_memory_with_more_revisions_than_the_limit_is_a_page_of_its_own() -> None:
    assert steps_pg._within([("a", 10), ("b", 0)], 4) == ["a"]


def test_a_user_page_takes_the_dependents_first() -> None:
    cut = [("a", 1), ("b", 1)]
    assert steps_pg._page([("d", 1)], cut, 6) == (["d"], ["a", "b"])
    # Trimmed: b waits for a later page.
    assert steps_pg._page([("d", 3)], cut, 6) == (["d"], ["a"])
    # The dependents alone pass the limit: none of the user's rows.
    assert steps_pg._page([("d", 7)], cut, 6) == (["d"], [])
    assert steps_pg._page([("d", 2), ("e", 2)], cut, 4) == (["d"], [])
    assert steps_pg._page([], cut, 6) == ([], ["a", "b"])


async def test_each_run_reads_the_page_size_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[int] = []

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[None]:
        yield None

    async def page(*args: Any) -> tuple[int, list[float], bool]:
        limits.append(args[-1])
        return 0, [], True

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_erase_page", page)
    for rows in (3, 7):
        monkeypatch.setattr(settings, "pg_erasure_page_rows", rows)
        await steps_pg._erase_once("o", ["ns"], None)
    assert limits == [3, 7]


@pytest.mark.parametrize(
    ("read_s", "write_s", "reads", "writes", "expected"),
    [
        # Three attempts of each call (30 s reads, 60 s inserts), and 10 s each.
        (30.0, 60.0, 2, 1, 390_000),
        (30.0, 60.0, 12, 1, 1_390_000),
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
    from server.core import ch

    monkeypatch.setattr(ch, "class_timeout_s", lambda cls: {"read": read_s, "write": write_s}[cls])
    monkeypatch.setattr(settings, "ch_replica_bound_retries", 2)
    monkeypatch.setattr(pg, "idle_timeout_ms", lambda: "20000")
    assert pg.idle_across_ch_ms(reads=reads, writes=writes) == expected


@pytest.mark.parametrize("found", [False, True])
async def test_a_user_page_sends_postgres_a_statement_within_its_idle_limit(
    monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """A user page's capture of 1000 memories, whose keys take several parts, traced with
    fake I/O: every run of ClickHouse calls between two Postgres statements fits the idle
    limit then in force, the page's own (`_erase_page`) until the capture raises it."""
    from types import SimpleNamespace

    from server.core import ch
    from server.erasure.store import refusals

    monkeypatch.setattr(ch, "class_timeout_s", lambda cls: {"read": 30.0, "write": 60.0}[cls])
    monkeypatch.setattr(settings, "ch_replica_bound_retries", 2)
    monkeypatch.setattr(refusals, "_PAGE", 2)
    events: list[tuple[str, str]] = []
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "content_key": None}
    sources = [
        {**identity, "memory_key": f"notes/decision/{n:06d}", "row": {"value": f'"fact {n}"'}}
        for n in range(1000)
    ]

    class Connection:
        async def cursor(self, sql: str, *args: Any) -> AsyncIterator[dict[str, Any]]:
            if "loom.memory_revisions" in sql:
                for source in sources:
                    yield source

        async def execute(self, sql: str, *args: Any) -> None:
            events.append(("pg", sql))

    class ClickHouse:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            events.append(("read", sql))
            # With `found`, each part's first chunk read fills a page; the next finds none.
            if found and "loom.memory_chunks" in sql and "after0" not in params:
                return [{"value": '"a chunk"', "page_key": ("k", n)} for n in range(2)]
            return []

    async def record(conn: Any, rows: Any, **_: Any) -> list[Any]:
        if rows:
            events.append(("pg", "INSERT INTO loom.memory_refusals"))
        return [dict(row) for row in rows]

    async def twin(ch: Any, rows: Any) -> None:
        if rows:
            events.append(("write", "INSERT INTO loom.memory_refusals"))

    policy = SimpleNamespace(record_postgres=record, insert_clickhouse=twin)
    monkeypatch.setattr(refusals, "current_policy", lambda: policy)
    monkeypatch.setattr(refusals, "_default_client", ClickHouse)
    await steps_pg._capture_history(Connection(), "r.org=$1", "org=$1", ["o"], "u")

    limit = pg.idle_across_ch_ms(writes=1)  # what `_erase_page` sets first
    gaps: list[tuple[int, int]] = []
    reads = writes = 0
    for kind, sql in [*events, ("pg", "COMMIT")]:
        if kind == "pg":
            assert pg.idle_across_ch_ms(reads=reads, writes=writes) <= limit, events
            gaps.append((reads, writes))
            if "idle_in_transaction_session_timeout" in sql:
                limit = int(sql.rsplit("= ", 1)[1])
            reads = writes = 0
        elif kind == "read":
            reads += 1
        else:
            writes += 1
    # The keys took several parts, so one gap held more than a part's two reads.
    assert max(reads for reads, _ in gaps) > 2

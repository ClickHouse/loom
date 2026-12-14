"""Under the Postgres authority a commit judges with no generation lock and takes its
namespace's generation row only in its one write statement, while the row still holds
the generation the commit judged (`pg_memory._JUDGE`, `pg_memory._WRITE`); a redaction
locks the key's head before it advances the row. On a Postgres database of the test's
own (LOOM_PG_DSN)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import pg
from server.memory.domain import suite_gate as suites
from server.memory.store import pg_memory, suite_gate
from server.memory.store.pg_publish import audit_row_for
from server.memory.store.rows import build_first_version_row, next_version
from server.settings import settings
from tests.integration._eventually import eventually
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG, NS = "o", "ns"


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async def no_suites(rows: Any, ch: Any) -> Any:
        return suites.SuiteAnswer(answered=frozenset(suites.pairs(suites.newest(rows))))

    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        # Three commits at once and the test's own reads.
        monkeypatch.setattr(settings, "pg_pool_max_size", 6)
        # Wide enough that only the test's own holds decide the order.
        monkeypatch.setattr(settings, "pg_commit_lock_timeout_ms", 20_000)
        monkeypatch.setattr(settings, "pg_admission_deadline_ms", 30_000)
        monkeypatch.setattr(suite_gate, "read", no_suites)  # no required suite covers these keys
        try:
            yield target
        finally:
            await pg.close_pool()


def _row(key: str, **over: Any) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    new = {
        "org": ORG,
        "namespace": NS,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "episodic",
        "value": f'"{key}"',
        "confidence": 0.9,
        "actor": "human:test",
        "source_class": "user",
        "content_sha256": hashlib.sha256(key.encode()).hexdigest(),
        "version": next_version(),
        **over,
    }
    return build_first_version_row(new, now=now)


async def _commit(key: str, **over: Any) -> pg_memory.Committed:
    row = _row(key, **over)
    audits = [audit_row_for(row, request_id="", writer="")]
    return await pg_memory.commit_versions(
        [row], audits, writer="human:test", rules={}, publisher_lease=False
    )


def _around_writes(
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[str], Awaitable[None]],
    after: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Await `before(key)` ahead of each commit's write statement and `after(key)` once it
    answered, inside the commit's transaction; `key` is the commit's first key."""
    transaction = pg.transaction

    class Held:
        def __init__(self, conn: Any) -> None:
            self.conn = conn

        def __getattr__(self, name: str) -> Any:
            return getattr(self.conn, name)

        async def fetch(self, sql: str, *args: Any) -> Any:
            if sql != pg_memory._WRITE:
                return await self.conn.fetch(sql, *args)
            key = args[9][0]  # $10: the heads' memory keys
            await before(key)
            answer = await self.conn.fetch(sql, *args)
            if after is not None:
                await after(key)
            return answer

    @contextlib.asynccontextmanager
    async def held_transaction(*a: Any, **kw: Any) -> AsyncIterator[Any]:
        async with transaction(*a, **kw) as conn:
            yield Held(conn)

    monkeypatch.setattr(pg, "transaction", held_transaction)


async def _seqs() -> dict[str, int]:
    rows = await pg.fetch(
        f"SELECT {pg_memory._meta('memory_key')} AS key, seq FROM loom.memory_revisions "
        "WHERE org = $1 AND namespace = $2",
        ORG,
        NS,
    )
    return {r["key"]: int(r["seq"]) for r in rows}


async def _waiting_on(table: str) -> bool:
    """Whether a statement on `table` waits for a lock."""
    return bool(
        await pg.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock' AND position($1 IN query) > 0",
            f"loom.{table}",
        )
    )


async def test_a_commit_another_lands_beside_writes_at_the_next_generation(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another commit of the namespace lands between this one's judgement and its write:
    the write finds the generation moved and writes nothing, and the commit judges again
    in its transaction and lands at the next generation."""
    await _commit("first")
    writes: list[str] = []

    async def before(key: str) -> None:
        writes.append(key)
        if writes == ["late"]:
            await _commit("between")

    _around_writes(monkeypatch, before)
    await _commit("late")
    assert writes == ["late", "between", "late"]
    assert await _seqs() == {"first": 1, "between": 2, "late": 3}
    assert await pg_memory.generation(ORG, NS) == 3


async def test_a_commit_whose_write_waited_on_anothers_keeps_the_row_and_lands_next(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This commit judged generation 1 and sends its write while another holds the
    generation row, written but not committed. The write waits, finds the row moved and
    writes nothing, but keeps it locked: a third commit then waits for this one, whose
    next write cannot miss. Had the write not compared the row again after its wait, its
    revision would take the seq the other committed."""
    await _commit("first")
    writes: list[str] = []
    late_judged, holder_wrote, holder_ends = asyncio.Event(), asyncio.Event(), asyncio.Event()
    third: list[asyncio.Task[Any]] = []

    async def before(key: str) -> None:
        writes.append(key)
        if writes == ["late"]:
            late_judged.set()
            await holder_wrote.wait()
        elif key == "late":
            # The first write missed after its wait: a third commit now waits for this one.
            third.append(asyncio.create_task(_commit("third")))
            await eventually(lambda: _waiting_on("scope_generations"), description="a wait")

    async def after(key: str) -> None:
        if key == "holder":
            holder_wrote.set()
            await holder_ends.wait()

    _around_writes(monkeypatch, before, after)
    late = asyncio.create_task(_commit("late"))
    try:
        await asyncio.wait_for(late_judged.wait(), 30)
        holder = asyncio.create_task(_commit("holder"))
        await asyncio.wait_for(holder_wrote.wait(), 30)
        await eventually(lambda: _waiting_on("scope_generations"), description="late waits")
    finally:
        holder_ends.set()
    await asyncio.wait_for(asyncio.gather(late, holder), 60)
    await asyncio.wait_for(third[0], 60)
    assert writes == ["late", "holder", "late", "third", "third"]
    assert await _seqs() == {"first": 1, "holder": 2, "late": 3, "third": 4}
    assert await pg_memory.generation(ORG, NS) == 4


async def test_a_redaction_waits_on_the_head_a_commit_judged_and_the_commit_lands(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit of a key judged it, its head locked, and has not written yet when a
    redaction of the key starts: the redaction waits on the head, not holding the
    generation row, so the commit's write takes the row and lands, and the redaction then
    finds the head moved. A redaction that took the row before the heads would hold what
    the commit's write waits for while it waits on the head."""
    first = await _commit("k")
    memory_id, version = str(first.rows[0]["memory_id"]), int(first.rows[0]["version"])
    judged, redacting = asyncio.Event(), asyncio.Event()

    async def before(key: str) -> None:
        judged.set()
        await redacting.wait()

    _around_writes(monkeypatch, before)
    commit = asyncio.create_task(_commit("k", memory_id=memory_id))
    await asyncio.wait_for(judged.wait(), 30)
    redaction = asyncio.create_task(
        pg_memory.redact(
            (ORG, NS, "a", "-", "-", "k"),
            memory_id,
            version,
            when=datetime.now(UTC),
            reason_blob="",
            head=(memory_id, version),
        )
    )
    try:
        await eventually(lambda: _waiting_on("memory_current"), description="the redaction")
    finally:
        redacting.set()
    second = await asyncio.wait_for(commit, 30)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await asyncio.wait_for(redaction, 30)
    assert second.seqs == [(ORG, NS, 2)]
    assert await pg_memory.generation(ORG, NS) == 2


async def test_a_commit_that_judged_before_a_redaction_judges_again(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redaction lands between a commit's judgement and its write. It advanced the
    namespace's generation with no revision of its own, so the commit's write misses and
    the commit judges again and lands after it."""
    first = await _commit("k")
    memory_id, version = str(first.rows[0]["memory_id"]), int(first.rows[0]["version"])
    writes: list[str] = []

    async def before(key: str) -> None:
        writes.append(key)
        if writes == ["other"]:
            await pg_memory.redact(
                (ORG, NS, "a", "-", "-", "k"),
                memory_id,
                version,
                when=datetime.now(UTC),
                reason_blob="",
                head=(memory_id, version),
            )

    _around_writes(monkeypatch, before)
    other = await _commit("other")
    assert writes == ["other", "other"]
    assert other.seqs == [(ORG, NS, 3)]
    assert await _seqs() == {"k": 1, "other": 3}
    assert await pg_memory.generation(ORG, NS) == 3

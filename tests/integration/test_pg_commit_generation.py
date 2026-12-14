"""Under the Postgres authority a commit judges with no generation lock and takes its
namespace's generation row only in its one write statement, while the row still holds
the generation the commit judged (`pg_memory._JUDGE`, `pg_memory._WRITE`), and a write
that misses rolls back to before the judgement; a redaction locks the key's head before
it advances the row. On a Postgres database of the test's own (LOOM_PG_DSN)."""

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


async def _commit(
    *keys: str, request: str = "", admission: pg_memory.Admission | None = None, **over: Any
) -> pg_memory.Committed:
    """Commit a new version of each of `keys` together, as request `request` (the first
    key when empty)."""
    rows = [_row(key, **over) for key in keys]
    audits = [audit_row_for(row, request_id="", writer="") for row in rows]
    return await pg_memory.commit_versions(
        rows,
        audits,
        writer="human:test",
        rules={},
        admission=admission,
        request_id=request or keys[0],
        publisher_lease=False,
    )


def _around_writes(
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[str], Awaitable[None]],
    after: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Await `before(request)` ahead of each commit's write statement and `after(request)`
    once it answered, inside the commit's transaction; `request` is the commit's request
    id."""
    transaction = pg.transaction

    class Held:
        def __init__(self, conn: Any) -> None:
            self.conn = conn

        def __getattr__(self, name: str) -> Any:
            return getattr(self.conn, name)

        async def fetch(self, sql: str, *args: Any) -> Any:
            if sql != pg_memory._WRITE:
                return await self.conn.fetch(sql, *args)
            fields = len(pg_memory._WriteArgs._fields)
            request = pg_memory._WriteArgs(*args[:fields]).request_ids[0]
            await before(request)
            answer = await self.conn.fetch(sql, *args)
            if after is not None:
                await after(request)
            return answer

    @contextlib.asynccontextmanager
    async def held_transaction(*a: Any, **kw: Any) -> AsyncIterator[Any]:
        async with transaction(*a, **kw) as conn:
            yield Held(conn)

    monkeypatch.setattr(pg, "transaction", held_transaction)


async def _seqs() -> dict[str, int]:
    """Each request's last revision seq."""
    rows = await pg.fetch(
        "SELECT request_id, max(seq) AS seq FROM loom.memory_revisions "
        "WHERE org = $1 AND namespace = $2 GROUP BY request_id",
        ORG,
        NS,
    )
    return {r["request_id"]: int(r["seq"]) for r in rows}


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


async def test_three_writers_of_a_new_key_land_in_turn(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`late` judges key k, which has no head, at generation 1. `holder` then writes k,
    holding the generation row and k's new head uncommitted, and late's write waits on
    the row. Once holder commits, late's write finds the row moved and writes nothing,
    but keeps it locked until it rolls back; meanwhile `third` judges k, locking the head
    holder created, and its write waits on that row. late rolls back to before its
    judgement, so third lands. late's next judgement waited on the head third held and
    read the generation from before third's commit, so late judges once more and lands
    after third. Had late kept the row, its new judgement would wait on the head third
    holds while third waits on the row: a deadlock, and a 503 for one of them."""
    await _commit("first")
    writes: list[str] = []
    late_judged, holder_wrote, holder_ends = asyncio.Event(), asyncio.Event(), asyncio.Event()
    third: list[asyncio.Task[Any]] = []

    async def before(request: str) -> None:
        writes.append(request)
        if writes == ["late"]:
            late_judged.set()
            await holder_wrote.wait()

    async def after(request: str) -> None:
        if request == "holder":
            holder_wrote.set()
            await holder_ends.wait()
        elif request == "late" and not third:
            # late's write missed after its wait and still holds the row.
            third.append(asyncio.create_task(_commit("k", request="third")))
            await eventually(lambda: _waiting_on("scope_generations"), description="a wait")

    _around_writes(monkeypatch, before, after)
    late = asyncio.create_task(_commit("k", request="late"))
    try:
        await asyncio.wait_for(late_judged.wait(), 30)
        holder = asyncio.create_task(_commit("k", request="holder"))
        await asyncio.wait_for(holder_wrote.wait(), 30)
        await eventually(lambda: _waiting_on("scope_generations"), description="late waits")
    finally:
        holder_ends.set()
    await asyncio.wait_for(asyncio.gather(late, holder), 60)
    await asyncio.wait_for(third[0], 60)
    assert writes == ["late", "holder", "third", "late", "late"]
    assert await _seqs() == {"first": 1, "holder": 2, "third": 3, "late": 4}
    assert await pg_memory.generation(ORG, NS) == 4


async def test_a_commit_that_misses_lets_go_of_its_heads_before_it_judges_again(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`batch` writes k2, which has no head, and k3, which has one, and its judgement
    locks k3. `new` creates k2 and lands before batch's write, which then misses; and
    `other`, judging k2 and k3, locks the head new created and waits on k3. batch rolls
    back to before its judgement, letting go of k3, so other lands; batch's next
    judgement waited on other's heads and read the generation from before other's
    commit, so batch judges once more and lands after it. Had batch kept k3, its new
    judgement would wait on k2, which other holds while it waits on k3."""
    await _commit("k3")
    writes: list[str] = []
    other: list[asyncio.Task[Any]] = []

    async def before(request: str) -> None:
        writes.append(request)
        if writes == ["batch"]:
            await _commit("k2", request="new")
            other.append(asyncio.create_task(_commit("k2", "k3", request="other")))
            await eventually(lambda: _waiting_on("memory_current"), description="other waits")

    _around_writes(monkeypatch, before)
    await asyncio.wait_for(_commit("k2", "k3", request="batch"), 60)
    await asyncio.wait_for(other[0], 60)
    assert writes == ["batch", "new", "other", "batch", "batch"]
    assert await _seqs() == {"k3": 1, "new": 2, "other": 4, "batch": 6}
    assert await pg_memory.generation(ORG, NS) == 6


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


async def test_a_copy_whose_source_a_redaction_scrubs_before_its_write_is_refused(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy of k's revision judges, and a redaction of that revision lands before the
    copy's write. The redaction advanced the namespace's generation, so the write misses,
    and the copy's new judgement finds its source scrubbed and refuses it (HeadMoved),
    with nothing written."""
    first = await _commit("k")
    memory_id, version = str(first.rows[0]["memory_id"]), int(first.rows[0]["version"])
    writes: list[str] = []

    async def before(request: str) -> None:
        writes.append(request)
        await pg_memory.redact(
            (ORG, NS, "a", "-", "-", "k"),
            memory_id,
            version,
            when=datetime.now(UTC),
            reason_blob="",
            head=(memory_id, version),
        )

    _around_writes(monkeypatch, before)
    admission = pg_memory.Admission(sources=[(memory_id, version)])
    with pytest.raises(pg_memory.HeadMoved):
        await _commit("copy", admission=admission)
    assert writes == ["copy"]
    assert await _seqs() == {"k": 1}
    assert await pg_memory.generation(ORG, NS) == 2

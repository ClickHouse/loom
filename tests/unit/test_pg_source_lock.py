"""The Postgres source lock: how a source write takes it, waits and refuses."""

import asyncio
import contextlib
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server.core import pg, rmt_carry
from server.core.errors import OverloadedError
from server.knowledge.app import sources
from server.knowledge.store import pg_source_lock


class _Conn:
    def __init__(self, busy: bool, lost: str = "") -> None:
        self.busy, self.lost = busy, lost
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any, **options: Any) -> str:
        self.statements.append((sql, args))
        self.timeout = options.get("timeout")
        if self.busy and "pg_advisory_lock(" in sql:
            raise asyncpg.LockNotAvailableError("lock timeout")
        if self.lost and self.lost in sql:
            raise asyncpg.ConnectionDoesNotExistError("connection lost")
        return "SELECT 1"


def _no_pool():
    raise AssertionError("the source lock never takes a pooled connection")


def _lock_session(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @asynccontextmanager
    async def dedicated(**kwargs):
        yield conn

    monkeypatch.setattr(pg_source_lock.pg, "dedicated", dedicated)
    monkeypatch.setattr(pg_source_lock.pg, "connection", _no_pool)


@pytest.mark.asyncio
async def test_a_busy_source_lock_is_overloaded_not_a_statement_timeout(monkeypatch):
    conn = _Conn(busy=True)
    _lock_session(monkeypatch, conn)
    with pytest.raises(OverloadedError, match="document sources of 'docs'"):
        async with pg_source_lock.exclusive("org", "docs", wait_s=2.5):
            pytest.fail("the lock was not held")
    (timeouts, timeout_args), (lock, lock_args) = conn.statements
    assert "lock_timeout" in timeouts and "statement_timeout" in timeouts
    # The statement timeout outlasts the lock wait, so lock_timeout decides.
    assert timeout_args == ("2500ms", "3500ms")
    assert "pg_advisory_lock(" in lock and lock_args == ("org", "docs")
    # The client timeout outlasts the lock wait too.
    assert conn.timeout == 3.5


@pytest.mark.asyncio
async def test_the_source_lock_is_held_for_the_block(monkeypatch):
    conn = _Conn(busy=False)
    _lock_session(monkeypatch, conn)
    async with pg_source_lock.exclusive("org", "docs", wait_s=0):
        assert len(conn.statements) == 2
    assert conn.statements[0][1] == ("1ms", "1001ms")


@pytest.mark.asyncio
# A failover can surface on the session's first statement or on the lock itself.
@pytest.mark.parametrize("statement", ["set_config(", "pg_advisory_lock("])
async def test_a_lost_connection_while_locking_is_a_postgres_outage(monkeypatch, statement):
    _lock_session(monkeypatch, _Conn(busy=False, lost=statement))
    with pytest.raises(pg.PostgresUnavailableError):
        async with pg_source_lock.exclusive("org", "docs", wait_s=1):
            pytest.fail("the lock was not held")


@pytest.mark.asyncio
async def test_a_source_write_holds_the_lock_within_its_lease_wait(monkeypatch):
    now = [100.0]
    held: list[float] = []
    inside = False

    @asynccontextmanager
    async def lease(name, *, ttl_s, wait_s, ch, **_kw):
        now[0] += 0.2  # the lease wait spends part of wait_s
        yield True

    @asynccontextmanager
    async def exclusive(org, namespace, *, wait_s):
        nonlocal inside
        held.append(wait_s)
        inside = True
        try:
            yield pg_source_lock.Hold()
        finally:
            inside = False

    monkeypatch.setattr(sources.pg, "enabled", lambda: True)
    monkeypatch.setattr(sources.leases, "holding", lease)
    monkeypatch.setattr(sources.pg_source_lock, "exclusive", exclusive)
    # Only this module's clock: the event loop keeps the real one.
    monkeypatch.setattr(sources, "time", SimpleNamespace(monotonic=lambda: now[0]))
    async with sources.sources_lease("org", "docs", wait_s=5.0):
        assert inside
    # The lock gets only what the lease wait left of the 5 s.
    assert held == [pytest.approx(4.8)] and not inside


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [True, False])
async def test_an_unanswered_source_write_keeps_the_lock_until_its_send_bound(
    monkeypatch, answered
):
    bound_s = 0.3
    released: list[float] = []

    @asynccontextmanager
    async def dedicated(**kwargs):
        try:
            yield _Conn(busy=False)
        finally:
            released.append(time.monotonic())

    @asynccontextmanager
    async def lease(name, *, ttl_s, wait_s, ch, settle_writes):
        # As leases.holding: the block's sends are tracked, and an unanswered one keeps
        # the lease key and fails the block.
        with rmt_carry.claim_writes(time.monotonic() + ttl_s) as pending:
            yield True
        if pending:
            raise sources.leases.LeaseUnavailable("claim has unanswered writes")

    monkeypatch.setattr(pg_source_lock.pg, "dedicated", dedicated)
    monkeypatch.setattr(pg_source_lock.pg, "connection", _no_pool)
    monkeypatch.setattr(sources.pg, "enabled", lambda: True)
    monkeypatch.setattr(sources.leases, "holding", lease)
    monkeypatch.setattr(sources.rmt_carry, "send_bound_s", lambda: bound_s)
    raised = pytest.raises(sources.leases.LeaseUnavailable)
    with contextlib.nullcontext() if answered else raised:
        async with sources.sources_lease("org", "docs", wait_s=1.0):
            rmt_carry.note_send("retire-insert")
            if answered:
                rmt_carry.note_ended("retire-insert")
    exited = time.monotonic()
    if answered:
        assert released and released[0] <= exited
        return
    # The insert can still land: a frame's shared request must not get the lock yet.
    await asyncio.sleep(bound_s / 3)
    assert not released
    for _ in range(100):
        if released:
            break
        await asyncio.sleep(0.02)
    assert released and released[0] - exited >= bound_s - 0.01


class _LostConn:
    async def fetch(self, *args: Any) -> list[Any]:
        raise asyncpg.ConnectionDoesNotExistError("connection lost")


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["approval", "account", "link"])
async def test_plain_worker_authority_reads_answer_an_outage_with_503(monkeypatch, read):
    from uuid import UUID

    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    @asynccontextmanager
    async def connection():
        yield _LostConn()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", connection)
    worker, digest = UUID(int=1), "a" * 64
    calls = {
        "approval": lambda: approvals.current_generation(
            "org", "docs", worker, digest, "live", False
        ),
        "account": lambda: accounts.current_reader_account(
            "org", "docs", "alice", worker, UUID(int=2)
        ),
        "link": lambda: readers.current(readers.LinkKey("org", "docs", UUID(int=3), "alice")),
    }
    with pytest.raises(pg.PostgresUnavailableError):
        await calls[read]()


@pytest.mark.asyncio
async def test_a_lock_connection_that_never_opens_is_a_postgres_outage(monkeypatch):
    async def connect(*args: Any, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(pg.settings, "pg_dsn", "postgres://u@h/d")
    monkeypatch.setattr(pg_source_lock.settings, "pg_statement_timeout_ms", 50)
    with pytest.raises(pg.PostgresUnavailableError):
        async with asyncio.timeout(5), pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held without a connection")


@pytest.mark.asyncio(loop_scope="function")
async def test_a_busy_session_class_is_overloaded_not_an_outage(monkeypatch, pg_clock):
    # Every short place of the process taken: the lock waits for one within the task's
    # bound, then answers OVERLOADED, never POSTGRES_UNAVAILABLE.
    monkeypatch.setattr(pg.settings, "pg_dedicated_max_sessions", 1)
    monkeypatch.setattr(pg.settings, "pg_statement_timeout_ms", 100)
    monkeypatch.setattr(pg, "_class_places_by_loop", type(pg._class_places_by_loop)())
    monkeypatch.setattr(pg, "_overloaded", dict.fromkeys(("pool", "short", "long", "proof"), 0))
    assert await pg._class_places("short").enter(0)
    started = pg_clock()
    with pytest.raises(pg.PgSessionBusyError):
        async with pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held without a session place")
    assert pg_clock() - started == pytest.approx(0.1)
    assert pg.pool_reading()["overloaded_total"]["short"] == 1


@pytest.mark.asyncio
async def test_a_lock_session_that_stops_answering_is_a_postgres_outage(monkeypatch):
    class _Silent(_Conn):
        async def execute(self, sql: str, *args: Any, **options: Any) -> str:
            # As asyncpg does: no reply ever comes, and the client timeout ends the wait.
            if options.get("timeout") is None:
                await asyncio.Event().wait()
            await asyncio.sleep(options["timeout"])
            raise TimeoutError

    monkeypatch.setattr(pg_source_lock.settings, "pg_statement_timeout_ms", 50)
    _lock_session(monkeypatch, _Silent(busy=False))
    started = time.monotonic()
    with pytest.raises(pg.PostgresUnavailableError):
        async with asyncio.timeout(5), pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held on a session that never answered")
    assert time.monotonic() - started < 1  # let go within the statement bound

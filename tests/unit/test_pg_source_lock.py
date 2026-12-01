"""The Postgres source lock refuses with OVERLOADED when a write holds it too long."""

from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest

from server.core.errors import OverloadedError
from server.knowledge.store import pg_source_lock


class _Conn:
    def __init__(self, busy: bool) -> None:
        self.busy = busy
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append((sql, args))
        if self.busy and "pg_advisory_lock(" in sql:
            raise asyncpg.LockNotAvailableError("lock timeout")
        return "SELECT 1"


def _pool(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @asynccontextmanager
    async def connection():
        yield conn

    monkeypatch.setattr(pg_source_lock.pg, "connection", connection)


@pytest.mark.asyncio
async def test_a_busy_source_lock_is_overloaded_not_a_statement_timeout(monkeypatch):
    conn = _Conn(busy=True)
    _pool(monkeypatch, conn)
    with pytest.raises(OverloadedError, match="document sources of 'docs'"):
        async with pg_source_lock.exclusive("org", "docs", wait_s=2.5):
            pytest.fail("the lock was not held")
    (timeouts, timeout_args), (lock, lock_args) = conn.statements
    assert "lock_timeout" in timeouts and "statement_timeout" in timeouts
    # The statement timeout outlasts the lock wait, so lock_timeout decides.
    assert timeout_args == ("2500ms", "3500ms")
    assert "pg_advisory_lock(" in lock and lock_args == ("org", "docs")


@pytest.mark.asyncio
async def test_the_source_lock_is_held_for_the_block(monkeypatch):
    conn = _Conn(busy=False)
    _pool(monkeypatch, conn)
    async with pg_source_lock.exclusive("org", "docs", wait_s=0):
        assert len(conn.statements) == 2
    assert conn.statements[0][1] == ("1ms", "1001ms")

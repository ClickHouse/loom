"""asyncpg's pool as `server.core.pg._acquire` uses it, with no Postgres behind it."""

from __future__ import annotations

import asyncio
import weakref
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.settings import settings


class FakePool:
    """A connect that takes `connect_s` and a release that takes `release_s`, counted."""

    def __init__(self, connect_s: float = 0.0, release_s: float = 0.0) -> None:
        self.connect_s, self.release_s = connect_s, release_s
        self.acquired = 0
        self.released = 0

    async def acquire(self, *, timeout: float) -> object:  # noqa: ASYNC109 — asyncpg's API
        async with asyncio.timeout(timeout):
            await asyncio.sleep(self.connect_s)
        self.acquired += 1
        return object()

    async def release(self, conn: object, *, timeout: float) -> None:  # noqa: ASYNC109
        await asyncio.sleep(self.release_s)
        self.released += 1


class LostAnswers:
    """A pooled connection whose commits land and lose their answers, as when the client's
    command timeout cuts a commit's standby wait. A statement outside a transaction commits
    on its own, so it raises; inside one it answers `row` (a status for `execute`, `row`
    as the value for `fetchval`), and the COMMIT raises. `landed` holds the statements whose
    commit landed."""

    def __init__(self, row: Any = None) -> None:
        self.row = row
        self.landed: list[str] = []
        self._open: list[str] | None = None

    def is_closed(self) -> bool:
        return False

    def transaction(self) -> LostAnswers:
        return self

    async def start(self) -> None:
        self._open = []

    async def commit(self) -> None:
        self.landed += self._open or []
        self._open = None
        raise TimeoutError

    async def rollback(self) -> None:
        self._open = None

    def _sent(self, sql: str) -> None:
        if self._open is None:
            self.landed.append(sql)
            raise TimeoutError
        self._open.append(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self._sent(sql)
        return "UPDATE 1"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self._sent(sql)
        return [] if self.row is None else [self.row]

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._sent(sql)
        return self.row

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._sent(sql)
        return self.row


class SilentStandbys(LostAnswers):
    """A pooled connection whose COMMIT lands and never answers, as when the standbys a
    commit waits for stay silent: the wait ends only when its caller is cancelled."""

    async def commit(self) -> None:
        self.landed += self._open or []
        self._open = None
        await asyncio.Event().wait()


def pooled(monkeypatch: pytest.MonkeyPatch, conn: Any) -> None:
    """Every pooled connection `pg` hands out is `conn`."""

    class _Pool:
        async def acquire(self, **_: float) -> Any:
            return conn

        async def release(self, held: Any, **_: float) -> None:
            return None

    async def pool() -> _Pool:
        return _Pool()

    monkeypatch.setattr(pg, "_pool_for_loop", pool)


async def opened_max_size(monkeypatch: pytest.MonkeyPatch) -> int:
    """The `max_size` `pg._pool_for_loop` opens this process's pool with, on a fake."""
    sizes: list[int] = []

    async def create_pool(_dsn: str, **kw: Any) -> FakePool:
        sizes.append(kw["max_size"])
        return FakePool()

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(settings, "pg_dsn", "postgres://u@h/d")
    monkeypatch.setattr(pg, "_pools", weakref.WeakKeyDictionary())
    monkeypatch.setattr(pg, "_expected", None)
    await pg._pool_for_loop()
    (size,) = sizes
    return size

"""A dedicated Postgres connection that answers the erasure census's and failover guard's
counts, for the tests of the steps that find a user's rows by the names they hold."""

from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import memory_names, steps_pg

Asked = list[tuple[str, tuple[Any, ...]]]


class CountConn:
    """A dedicated connection that answers every count with 1 (a row of counts with 1 in
    each) and records each, with the statements it sends and where its transactions begin
    and end."""

    def __init__(self) -> None:
        self.asked: Asked = []

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.asked.append((sql, args))
        return 1

    async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
        return []

    async def fetchrow(self, sql: str, *args: Any) -> defaultdict[str, int]:
        """A row of counts: 1 under every name."""
        self.asked.append((sql, args))
        return defaultdict(lambda: 1)

    async def execute(self, sql: str, *args: Any, **_: Any) -> str:
        self.asked.append((sql, args))
        return ""

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.asked.append(("BEGIN", ()))
        yield
        self.asked.append(("COMMIT", ()))


def counting(monkeypatch: pytest.MonkeyPatch) -> CountConn:
    """The connection every `pg.dedicated` yields from now on, under the Postgres authority,
    with no report held and no memory of another's that the user wrote or settled a conflict
    of (`memory_names`)."""
    conn = CountConn()

    async def _named(*_: Any, **__: Any) -> memory_names.Named:
        return memory_names.Named()

    @contextlib.asynccontextmanager
    async def _dedicated(**_: Any) -> AsyncIterator[CountConn]:
        yield conn

    async def _held(_conn: Any, org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", _dedicated)
    monkeypatch.setattr(steps_pg, "_held_reports", _held)
    monkeypatch.setattr(memory_names, "named_memories", _named)
    return conn


def on_a_bitmap_read(count: str, *args: Any) -> Asked:
    """What a count of a user's rows by a name they hold sends: `count` alone in a
    transaction, under the settings that force a bitmap read of an index."""
    return [("BEGIN", ()), (steps_pg._BITMAP_READ, ()), (count, args), ("COMMIT", ())]

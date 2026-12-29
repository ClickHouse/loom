"""What the tests of the erasure steps share: a dedicated Postgres connection that answers
a step's page reads from scripted pages, for the steps that erase a table a page at a time,
and the bound on the names one line of a step's log lists."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_pg

# The bytes of the longest list of names a line holds, as `quoted_name` bounds one name.
LISTED_BYTES = 2_046

Statements = list[tuple[str, tuple[Any, ...]]]


class PageConn:
    """A dedicated connection that records each transaction's statements and answers the
    page reads from scripted pages, in order. `undone` holds the transactions an error
    left: a connection commits a transaction block that ends and rolls back one an error
    leaves."""

    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.transactions: list[Statements] = []
        self.undone: list[Statements] = []
        self.in_tx = False

    @contextlib.asynccontextmanager
    async def _tx(self) -> AsyncIterator[None]:
        assert not self.in_tx
        self.in_tx = True
        self.transactions.append([])
        try:
            yield
        except BaseException:
            self.undone.append(self.transactions[-1])
            raise
        finally:
            self.in_tx = False

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._tx()

    def _record(self, sql: str, args: tuple[Any, ...]) -> None:
        assert self.in_tx, sql  # every statement of the step is in a page's transaction
        self.transactions[-1].append((sql, args))

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._record(sql, args)
        return self.pages.pop(0) if self.pages else []

    async def execute(self, sql: str, *args: Any) -> str:
        self._record(sql, args)
        return f"DELETE {len(args[-1])}" if sql.startswith("DELETE") else "OK"


def serve_pages(monkeypatch: pytest.MonkeyPatch, conn: PageConn) -> None:
    """`conn` is the connection `pg.dedicated` yields from now on, to a caller that asks
    for a long session and nothing else, and the mark of a step that ended is a `MARK`
    statement it records."""

    @contextlib.asynccontextmanager
    async def _dedicated(**kw: Any) -> AsyncIterator[PageConn]:
        assert kw == {"session_class": "long"}
        yield conn

    async def _mark(c: Any, org: str) -> None:
        await c.execute("MARK", org)

    monkeypatch.setattr(pg, "dedicated", _dedicated)
    monkeypatch.setattr(steps_pg, "_mark_step", _mark)

"""`PageConn` plays the dedicated Postgres connection of an erasure step that erases a
table a page at a time (`steps_pg._delete_user_pages`, `_delete_namespace_pages`): it
answers the page reads from its scripted pages, keeps each transaction's statements, tells
a transaction that ended from one an error left, and refuses a statement outside a
transaction. `serve_pages` puts it where `pg.dedicated` yields it, and `LISTED_BYTES` is the
bound a line's list of names is held to."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import pg
from server.core.listed_names import leading_names
from server.erasure.store import steps_pg
from tests.unit._erasure_steps import LISTED_BYTES, PageConn, serve_pages


def test_each_transaction_keeps_its_statements_and_the_reads_answer_the_pages_in_order() -> None:
    """Fails when a read answers a page out of order or a row after the last page, when a
    statement is kept under another transaction than its own, or when a delete's answer
    does not count the ids it was sent."""
    first, second = [{"id": "a"}], [{"id": "b"}]
    conn = PageConn([first, second])

    async def run() -> list[Any]:
        got: list[Any] = []
        async with conn.transaction():
            got.append(await conn.fetch("READ", "o", 2))
            got.append(await conn.execute("DELETE FROM t", "o", ["a", "b", "c"]))
        async with conn.transaction():
            got.append(await conn.fetch("READ", "o", 2))
            got.append(await conn.execute("UPDATE t", "o", ["b"]))
        async with conn.transaction():
            got.append(await conn.fetch("READ", "o", 2))
        return got

    assert asyncio.run(run()) == [first, "DELETE 3", second, "OK", []]
    assert conn.transactions == [
        [("READ", ("o", 2)), ("DELETE FROM t", ("o", ["a", "b", "c"]))],
        [("READ", ("o", 2)), ("UPDATE t", ("o", ["b"]))],
        [("READ", ("o", 2))],
    ]
    assert conn.undone == []


def test_a_transaction_an_error_leaves_is_undone_and_one_that_ends_is_not() -> None:
    """Fails when `undone` holds a transaction that ended, or lacks the one an error
    left: a case reads there whether a page's writes were committed."""
    conn = PageConn([])

    async def run() -> None:
        async with conn.transaction():
            await conn.execute("UPDATE kept", "o")
        with pytest.raises(RuntimeError, match="left"):
            async with conn.transaction():
                await conn.execute("UPDATE lost", "o")
                raise RuntimeError("left")
        async with conn.transaction():
            await conn.execute("UPDATE after", "o")

    asyncio.run(run())
    assert conn.transactions == [
        [("UPDATE kept", ("o",))],
        [("UPDATE lost", ("o",))],
        [("UPDATE after", ("o",))],
    ]
    assert conn.undone == [[("UPDATE lost", ("o",))]]


def test_a_statement_outside_a_transaction_and_a_transaction_inside_one_fail() -> None:
    """Fails when the connection takes a statement outside a transaction, which a step's
    page never sends, or opens a transaction inside another."""
    conn = PageConn([[{"id": "a"}]])

    async def outside() -> None:
        await conn.fetch("READ", "o")

    async def nested() -> None:
        async with conn.transaction(), conn.transaction():
            pass

    with pytest.raises(AssertionError, match="READ"):
        asyncio.run(outside())
    assert conn.pages == [[{"id": "a"}]]  # the refused read took no page
    with pytest.raises(AssertionError):
        asyncio.run(nested())
    assert conn.transactions == [[]] and conn.undone == [[]]


def test_serve_pages_yields_the_connection_to_a_long_session_and_records_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `pg.dedicated` yields another connection, yields this one to a caller
    that asks for another session, or when the mark of a step that ended is not a
    statement the connection records."""
    conn = PageConn([])
    serve_pages(monkeypatch, conn)

    async def run() -> None:
        async with pg.dedicated(session_class="long") as got:
            assert got is conn
            async with got.transaction():
                await steps_pg._mark_step(got, "o")

    async def short() -> None:
        async with pg.dedicated():
            pass

    asyncio.run(run())
    assert conn.transactions == [[("MARK", ("o",))]]
    with pytest.raises(AssertionError):
        asyncio.run(short())


def test_listed_bytes_is_the_bound_a_line_holds_its_list_of_names_to() -> None:
    """Fails when `LISTED_BYTES` is not the longest list `leading_names` writes: a list of
    that many bytes is listed whole, and one byte more leaves its last entry counted."""
    at_bound = ["a" * 1_000, "b" * (LISTED_BYTES - 1_002)]
    assert len(", ".join(at_bound).encode()) == LISTED_BYTES
    assert leading_names(at_bound) == (", ".join(at_bound), 0)
    assert leading_names([at_bound[0], at_bound[1] + "b"]) == (at_bound[0], 1)

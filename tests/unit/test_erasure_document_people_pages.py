"""The Postgres side of a user erasure's rewrite of the user's name on other writers'
documents (`scrub_pg_document_people`): it runs in pages of `pg_erasure_page_rows` heads
and owed rows, each committed and then waited out, and a run after one that stopped
between a page and its wait waits out the publishers that page left."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.erasure.store import mutations, steps_pg
from server.settings import settings
from tests.unit._document_people_conn import HEADS, OWED, DocumentPeopleConn

Address = tuple[str, str]
Owed = tuple[str, str, int]
A, B, C = ("docs", "kb://a.md"), ("docs", "kb://b.md"), ("team", "kb://c.md")
SAGA = "00000000-0000-0000-0000-0000000000e1"
CUT = datetime(2026, 3, 1)


# The user's name in a document row, in one person column.
_NAMED = {next(iter(PERSON_COLUMNS)): "human:Ana"}


def _conn(
    heads: Sequence[Address] = (), owed: Sequence[Owed] = (), fenced: float | None = None
) -> DocumentPeopleConn:
    """A connection to an org whose heads `heads` and owed rows `owed` (keys, in key order)
    each name the user in one value, an owed row's lease its version in seconds left, and
    the latest fence of whose deliveries is `fenced` seconds from now."""
    rows = {
        HEADS: [{"namespace": ns, "source_uri": uri, **_NAMED} for ns, uri in heads],
        OWED: [
            {"namespace": ns, "source_uri": uri, "version": v, "left_s": float(v), **_NAMED}
            for ns, uri, v in owed
        ],
    }
    return DocumentPeopleConn(rows, fenced)


def _scrubbing(
    monkeypatch: pytest.MonkeyPatch, conn: DocumentPeopleConn, *, stop: bool = False
) -> list[list[float]]:
    """Every `pg.dedicated` yields `conn` under the Postgres authority; the leases each
    wait covered, in order, the wait recorded among the statements. With `stop`, the first
    wait raises, as in a process that stopped there."""
    waited: list[list[float]] = []

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[DocumentPeopleConn]:
        yield conn

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)
        conn.statements.append(("WAIT", ()))
        if stop:
            raise asyncio.CancelledError  # the process shutting down

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    return waited


def _pages(statements: Sequence[tuple[str, tuple[Any, ...]]]) -> list[list[tuple[str, Any]]]:
    """The statements of each transaction, in order."""
    pages: list[list[tuple[str, Any]]] = []
    inside = False
    for sql, args in statements:
        if sql in ("BEGIN", "COMMIT"):
            inside = sql == "BEGIN"
            pages += [[]] if inside else []
        elif inside:
            pages[-1].append((sql, args))
    return pages


def _scrub(**kw: Any) -> steps_pg.ScrubbedHeads:
    with mutations.saga_scope(SAGA), mutations.step_scope("document_people.scrub"):
        return asyncio.run(steps_pg.scrub_pg_document_people("o", ["ana", "a\x00"], **kw))


def test_the_postgres_name_rewrite_runs_in_pages_each_committed_and_waited_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page locks more than `pg_erasure_page_rows` heads or owed rows, which
    commits of those heads wait for; when a page takes a row an earlier page took, or
    skips one; when it locks an owed row before the heads, against a commit's order; when
    a page waits for another page's publishers, or none, before the next begins; when the
    owed rows' leases are not kept in their `fenced_until` for a later run; or when the
    step answers other than every value rewritten and every head's address."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    owed = [(*A, 1), (*A, 2), (*B, 3), (*C, 4), (*C, 5)]
    conn = _conn(heads=[A, B, C], owed=owed)
    waited = _scrubbing(monkeypatch, conn)
    assert _scrub() == (3 + 5, [A, B, C])
    sql = [s for s, _ in conn.statements]
    # The values a spelling widens by, then the org's fences, under no lock; the step marks
    # nothing.
    assert "octet_length(v) > length(v)" in sql[0] and conn.statements[0][1] == ("o",)
    assert "max(d.fenced_until) - now()) FROM loom.knowledge_deliveries d" in sql[1]
    assert conn.statements[1][1] == ("o",) and sql[2] == "BEGIN"
    assert not any("erasure_ledger" in s for s in sql)
    # Each page commits, then waits out the leases it read, before the next begins.
    assert [s for s in sql if s in ("BEGIN", "COMMIT", "WAIT")] == ["BEGIN", "COMMIT", "WAIT"] * 3
    assert waited == [[1.0, 2.0], [3.0, 4.0], [5.0]]
    pages = _pages(conn.statements)
    tables = [
        ["heads" if "FROM loom.knowledge_heads" in s else "owed" for s, _ in p] for p in pages
    ]
    # The heads, then the owed rows; the third page finds no head left to read.
    assert tables == [["heads", "owed"], ["heads", "owed"], ["owed"]]
    first = ("o", ["ana"], ERASED, 2)  # the name Postgres cannot store left out
    assert [a for p in pages for s, a in p if "knowledge_heads" in s] == [first, (*first, *B)]
    assert [a for p in pages for s, a in p if "knowledge_deliveries" in s] == [
        first,
        (*first, *A, 2),
        (*first, *C, 4),
    ]
    heads, owed_page = pages[1][0][0], pages[1][1][0]
    assert "AND (namespace, source_uri) > ($5, $6) ORDER BY org, namespace, source_uri" in heads
    assert "LIMIT $4 FOR UPDATE" in heads and "AND l.n > 0" in heads
    assert (
        "AND (namespace, source_uri, version) > ($5, $6, $7) ORDER BY org, namespace" in owed_page
    )
    # A head and an owed row are rewritten as they are locked, in each person column.
    for statement, table in (
        (heads, "loom.knowledge_heads h"),
        (owed_page, "loom.knowledge_deliveries d"),
    ):
        assert f"UPDATE {table} SET row = row || jsonb_strip_nulls(jsonb_build_object(" in statement
        assert all(f"'{key}', CASE WHEN " in statement for key in PERSON_COLUMNS)
    # An owed row keeps its lease for a later run, and its token: no claim renews it.
    assert "fenced_until = GREATEST(d.fenced_until, NULLIF(d.lease_until, 'infinity'))" in owed_page
    assert "lease_token" not in owed_page

    # Bounded to the time a name was set: a head naming the user is locked whatever its
    # name's time, for its address; an owed row only when a name was set before the bound.
    # A name set at no known time (`_NAMED`) is no match: the head's name set before the
    # bound is still rewritten, and counted alone.
    conn = _conn(heads=[A])
    conn.rows[HEADS][0] |= {"protected_by": "human:ana", "protected_at": "2026-02-01 00:00:00"}
    _scrubbing(monkeypatch, conn)
    assert _scrub(before=CUT) == (1, [A])
    assert conn.rows[HEADS][0] == {"namespace": A[0], "source_uri": A[1], **_NAMED} | {
        "protected_by": ERASED,
        "protected_at": "2026-02-01 00:00:00",
    }
    (heads_page, heads_args), (owed_page, owed_args) = _pages(conn.statements)[0]
    assert heads_args == owed_args == ("o", ["ana"], ERASED, CUT, 2)
    lock = heads_page.split(" FROM loom.knowledge_heads WHERE ")[1].split(" ORDER BY")[0]
    assert "< $4" not in lock and "< $4" in heads_page
    lock = owed_page.split(" FROM loom.knowledge_deliveries WHERE ")[1].split(" ORDER BY")[0]
    assert all(f"(row->>'{set_at}')::timestamp < $4" in lock for set_at in PERSON_COLUMNS.values())
    # Postgres answers NULL for that name's condition: each count term takes only a true
    # one, so a NULL neither skips the head's rewrite nor fails the page.
    for statement in (heads_page, owed_page):
        count = statement.split("WITH locked AS (SELECT ")[1].split(" AS n FROM ")[0]
        assert count.count(") IS TRUE)::int") == len(PERSON_COLUMNS) == count.count("::int")

    # Without the Postgres authority, or with no name Postgres can store: nothing.
    conn = _conn(heads=[A])
    _scrubbing(monkeypatch, conn)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert _scrub() == (0, [])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert asyncio.run(steps_pg.scrub_pg_document_people("o", ["a\x00"])) == (0, [])
    assert conn.statements == []


def test_a_rerun_after_a_run_stopped_between_a_page_and_its_wait_waits_out_its_publishers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run of the rewrite after one that committed a page and stopped before
    its wait (the process died) returns without waiting: it finds that page's rows
    rewritten, so it reads no lease of theirs, and the ClickHouse rewrite after it would
    run while a publisher that read an owed row before that commit can still land it
    naming the user. The step marks nothing in the saga's ledger row; the fences that page
    left on the org's deliveries say so, read before the first page and waited out with
    it, a run that finds nothing left too."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 1)
    conn = _conn(heads=[A, B], owed=[(*A, 7), (*B, 8)])
    _scrubbing(monkeypatch, conn, stop=True)
    with pytest.raises(asyncio.CancelledError):
        _scrub()
    sql = [s for s, _ in conn.statements]
    assert sql.count("BEGIN") == 1 and sql[-2:] == ["COMMIT", "WAIT"]

    # The run again over the same rows: the first page's are rewritten, its fence's lease
    # is left.
    conn = DocumentPeopleConn(conn.rows, fenced=30.0)
    waited = _scrubbing(monkeypatch, conn)
    assert _scrub() == (2, [B])
    sql = [s for s, _ in conn.statements]
    assert "max(d.fenced_until)" in sql[1] and sql.index("BEGIN") == 2
    assert waited == [[30.0, 8.0], []]

    # A run that finds every row rewritten still waits out the fence.
    conn = DocumentPeopleConn(conn.rows, fenced=30.0)
    waited = _scrubbing(monkeypatch, conn)
    assert _scrub() == (0, [])
    assert waited == [[30.0]]

    # No fence in the org: no wait for one.
    conn = _conn(heads=[A], owed=[(*A, 7)])
    waited = _scrubbing(monkeypatch, conn)
    _scrub()
    assert waited == [[7.0], []]


def test_a_name_with_a_capital_beyond_ascii_is_rewritten_as_clickhouse_only_rewrites_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page matches a name only by its fold under "C": a head naming
    `JOSÉ@x.io` keeps it for the spelling `josé@x.io`, which ClickHouse-only's lowerUTF8
    matches. The pages bind the spelling with the fold of each wide name that lowers to it,
    and another person's wide name is left."""
    conn = _conn(heads=[A, B])
    key = next(iter(PERSON_COLUMNS))
    conn.rows[HEADS][0][key] = "human:JOSÉ@x.io"
    conn.rows[HEADS][1][key] = "human:JOSÈ@x.io"
    _scrubbing(monkeypatch, conn)
    with mutations.saga_scope(SAGA), mutations.step_scope("document_people.scrub"):
        assert asyncio.run(steps_pg.scrub_pg_document_people("o", ["josé@x.io"])) == (1, [A])
    assert [r[key] for r in conn.rows[HEADS]] == [ERASED, "human:JOSÈ@x.io"]
    heads_args = next(a for s, a in conn.statements if "FROM loom.knowledge_heads WHERE" in s)
    assert heads_args[1] == ["josÉ@x.io", "josé@x.io"]

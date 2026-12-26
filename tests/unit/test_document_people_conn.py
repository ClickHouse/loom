"""`DocumentPeopleConn` answers a page of an org's document heads or owed rows as the
paged rewrite's statements do in Postgres (`steps_pg._PeopleRewrite`): past its key
bound and up to its size, the rows naming the user, each name set before the page's time
bound rewritten and counted, and a name with no set time neither."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from server.erasure.domain.scopes import ERASED
from tests.unit._document_people_conn import HEADS, OWED, DocumentPeopleConn

CUT = datetime(2026, 3, 1)
EARLY, LATE = "2026-02-01 00:00:00", "2026-04-01 00:00:00"


def _rows() -> list[dict[str, Any]]:
    """Four rows in key order: the user's name set before the cut, someone else's, the
    user's set after the cut and at no known time, and the user's set before the cut and
    at no known time."""
    return [
        {"namespace": "docs", "source_uri": "a", "published_by": "human:Ana", "ingested_at": EARLY},
        {"namespace": "docs", "source_uri": "b", "published_by": "human:bob", "ingested_at": EARLY},
        {
            "namespace": "docs",
            "source_uri": "c",
            "published_by": "process:ana",
            "ingested_at": LATE,
            "protected_by": "human:ana",
        },
        {
            "namespace": "team",
            "source_uri": "d",
            "published_by": "human:user:ana",
            "ingested_at": EARLY,
            "hidden_visible_by": "human:ana",
        },
    ]


def _page(
    conn: DocumentPeopleConn,
    table: str,
    limit: int,
    after: tuple[Any, ...] = (),
    before: datetime | None = None,
) -> list[tuple[Any, ...]]:
    """A page of `table` bound as the rewrite binds it (the org, the spellings, ERASED and
    the time bound if any, then the page size and the key bound): each row's key, `n` and
    `left_s`."""
    bound = [] if before is None else [before]
    sql = f"SELECT * FROM {table} WHERE org = $1 LIMIT ${4 + len(bound)} FOR UPDATE"
    rows = asyncio.run(conn.fetch(sql, "o", ["ana"], ERASED, *bound, limit, *after))
    return [tuple(r.values()) for r in rows]


def test_a_page_takes_the_rows_naming_the_user_past_its_key_bound_up_to_its_size() -> None:
    """Fails when a page takes a row at or before its key bound, more rows than its size, or
    a row naming someone else; or when it leaves a name unrewritten or counts one it left."""
    rows = _rows()
    conn = DocumentPeopleConn({HEADS: rows, OWED: []})
    assert _page(conn, HEADS, 2) == [("docs", "a", 1, None), ("docs", "c", 2, None)]
    assert _page(conn, HEADS, 2, ("docs", "c")) == [("team", "d", 2, None)]
    assert _page(conn, HEADS, 2, ("team", "d")) == []
    assert [
        (r["published_by"], r.get("protected_by"), r.get("hidden_visible_by")) for r in rows
    ] == [
        (ERASED, None, None),
        ("human:bob", None, None),
        (ERASED, ERASED, None),
        (ERASED, None, ERASED),
    ]
    assert conn.statements[0] == (
        "SELECT * FROM loom.knowledge_heads WHERE org = $1 LIMIT $4 FOR UPDATE",
        ("o", ["ana"], ERASED, 2),
    )


def test_a_bounded_page_rewrites_only_names_set_before_its_bound() -> None:
    """Fails when a bounded page rewrites or counts a name set after its bound or at no
    known time, skips a head naming the user whatever the name's time, takes an owed row
    with no name set before the bound, or leaves a row's other name set before it."""
    heads, owed = _rows(), [{**r, "version": 1, "left_s": 9.0} for r in _rows()]
    conn = DocumentPeopleConn({HEADS: heads, OWED: owed})
    assert _page(conn, HEADS, 5, before=CUT) == [
        ("docs", "a", 1, None),
        ("docs", "c", 0, None),
        ("team", "d", 1, None),
    ]
    assert _page(conn, OWED, 5, ("docs", "a", 1), CUT) == [("team", "d", 1, 1, 9.0)]
    for rows in (heads, owed):
        assert [(r["source_uri"], r["published_by"], r.get("hidden_visible_by")) for r in rows] == [
            ("a", ERASED if rows is heads else "human:Ana", None),
            ("b", "human:bob", None),
            ("c", "process:ana", None),
            ("d", ERASED, "human:ana"),
        ]
    assert heads[2]["protected_by"] == "human:ana"


def test_the_fence_read_and_a_transaction_are_recorded() -> None:
    """Fails when the fence read answers other than the connection's fence, or when a
    transaction's ends are not recorded around its statements."""

    async def run(conn: DocumentPeopleConn) -> float | None:
        async with conn.transaction():
            return await conn.fetchval("SELECT  max(d.fenced_until)\n FROM d", "o")

    conn = DocumentPeopleConn({HEADS: [], OWED: []}, fenced=30.0)
    assert asyncio.run(run(conn)) == 30.0
    assert conn.statements == [
        ("BEGIN", ()),
        ("SELECT max(d.fenced_until) FROM d", ("o",)),
        ("COMMIT", ()),
    ]
    assert asyncio.run(DocumentPeopleConn({}).fetchval("SELECT 1")) is None

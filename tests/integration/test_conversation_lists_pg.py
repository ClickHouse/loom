"""A conversation's stored access lists under the Postgres authority, against Postgres on a
database of the test's own (LOOM_PG_DSN): `source_access.conversation_lists` runs its
statement on the knowledge heads of the conversation's key range and answers the distinct
lists of the chat source's live copies there, leaving out a deleted or superseded head,
another source's copy and the copies of a conversation whose id starts with this one's;
more lists, or more rows of the range, than one read takes read as none
(server/knowledge/store/source_access.py)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.slack import channel_prefix
from server.knowledge.domain.sources import mirror_uri
from server.knowledge.store import source_access
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "acme"
MIRROR = "acl-" + "7" * 24
CHAT = "00000000-0000-4000-8000-0000000000e1"
OTHER = "00000000-0000-4000-8000-0000000000e2"
# Two conversations whose ids share a start: the first one's range holds none of the
# second's addresses.
PREFIX = channel_prefix("T1", "C1")
LONGER = channel_prefix("T1", "C12")
MEMBERS = to_json(AccessList(emails=("ann@example.com", "bo@example.com")))
GUEST = to_json(AccessList(emails=("ann@example.com", "bo@example.com", "cy@example.com")))
OUTSIDE = to_json(AccessList(emails=("dee@example.com",)))


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A connection to a database of the test's own, which the authority's reads use."""
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        held = await asyncpg.connect(dsn)
        await pg.init_connection(held)
        try:
            yield held
        finally:
            await held.close()
            await pg.close_pool()


async def _head(
    conn: Any,
    address: str,
    access_json: str,
    *,
    source_id: str = CHAT,
    deleted: bool = False,
    superseded: bool = False,
) -> None:
    """A head of the mirror at the copy address of `address` for `source_id`, as a commit
    stores it: its row with no text."""
    row: dict[str, Any] = {"access_json": access_json, "superseded_at": None}
    if superseded:
        row["superseded_at"] = "2026-01-02 03:04:05.000"
    await conn.execute(
        "INSERT INTO loom.knowledge_heads "
        "(org, namespace, source_uri, version, revision, deleted, user_id, row) "
        "VALUES ($1, $2, $3, 1, 1, $4, '-', $5)",
        ORG,
        MIRROR,
        mirror_uri(address, source_id),
        deleted,
        row,
    )


async def _lists() -> list[str] | None:
    return await source_access.conversation_lists(ORG, MIRROR, CHAT, PREFIX)


async def test_the_lists_are_the_live_copies_of_the_conversations_range(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads' statement does not run on Postgres, or takes a deleted or
    superseded head, another source's copy or a copy of the conversation whose id starts
    with this one's, or answers past its bounds."""
    assert pg.enabled()
    assert await _lists() == []
    await _head(conn, PREFIX + "1700000000.000100", MEMBERS)
    await _head(conn, PREFIX + "day/2026-01-02", MEMBERS)
    await _head(conn, PREFIX + "1700000000.000200", OUTSIDE, deleted=True)
    await _head(conn, PREFIX + "1700000000.000300", OUTSIDE, superseded=True)
    await _head(conn, PREFIX + "1700000000.000400", OUTSIDE, source_id=OTHER)
    await _head(conn, LONGER + "1700000000.000500", OUTSIDE)
    assert await _lists() == [MEMBERS]

    # A turn rewriting the copies holds two lists for a while: both are read.
    await _head(conn, PREFIX + "1700000000.000600", GUEST)
    assert sorted(await _lists() or []) == sorted([MEMBERS, GUEST])
    # The range holds six heads: a bound below that reads as no list.
    monkeypatch.setattr(source_access, "CONVERSATION_ROWS_MAX", 5)
    assert await _lists() is None
    monkeypatch.setattr(source_access, "CONVERSATION_ROWS_MAX", 6)
    assert sorted(await _lists() or []) == sorted([MEMBERS, GUEST])
    # A third live list is more than one read takes.
    await _head(conn, PREFIX + "1700000000.000700", OUTSIDE)
    monkeypatch.setattr(source_access, "CONVERSATION_ROWS_MAX", 100)
    assert await _lists() is None

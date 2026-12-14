"""The seal of the rows stored plain, run once before a process serves under the Postgres
authority (storage-authority.md, "Content keys").

A build before content keys stored every memory head and revision, knowledge head and
delivery and replay answer plain, and so does the copy of a ClickHouse deployment into
Postgres (`loom authority migrate`). A boot that finds no mark in `loom.content_seal`
seals them, under a session advisory lock so that processes booting together seal once:
it walks each table in key order, a page of rows a transaction, seals each plain row
under its content id's key, then rewrites the tables (`VACUUM FULL`), so that no plain
copy an update left in a freed page stays, and sets the mark. A boot cut short walks
again from the first row and skips the sealed ones. A boot that finds no mark follows a
full stop (upgrades.md) or the authority switch (authority-migration.md), and every
booting process waits on the lock before it serves, so the rewrite's exclusive lock
holds back no request.
"""

from __future__ import annotations

import logging

from server.core import content_keys, idempotency, pg
from server.core.ch import query_tag
from server.knowledge.domain import sealed_documents
from server.memory.store import pg_content_keys

log = logging.getLogger("loom.memory.content_seal")

# A fixed key for pg_advisory_lock: every booting process seals under it.
_LOCK_KEY = 0x6C6F6F6D_7365616C  # "loomseal"
# not a setting: rows a seal transaction locks and rewrites, and the stored bytes it
# reads past its first row
_PAGE_ROWS = 1000
_PAGE_BYTES = 32 << 20
# The tables whose writers seal what they store.
_TABLES = (
    pg_content_keys.HEADS,
    pg_content_keys.REVISIONS,
    sealed_documents.HEADS,
    sealed_documents.DELIVERIES,
    idempotency.ANSWERS,
)


async def seal_at_boot() -> int:
    """Under the Postgres authority, seal the rows stored plain unless an earlier boot did;
    the rows sealed."""
    if not pg.enabled():
        return 0
    sealed = 0
    with query_tag("boot.content_seal"):
        async with pg.migration_session() as conn:
            # Held until the session closes.
            await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM loom.content_seal)"):
                return 0
            for table in _TABLES:
                after = None
                while True:
                    async with conn.transaction():
                        n, after = await content_keys.seal_plain(
                            conn, table, after, _PAGE_ROWS, _PAGE_BYTES
                        )
                    sealed += n
                    if after is None:
                        break
            await conn.execute(f"VACUUM FULL {', '.join(f'loom.{t.table}' for t in _TABLES)}")
            await conn.execute(
                "INSERT INTO loom.content_seal (sealed_at) VALUES (now()) ON CONFLICT DO NOTHING"
            )
    log.info("sealed %d rows stored plain under their content keys", sealed)
    return sealed

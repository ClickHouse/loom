"""The one-time step `texts_copied:knowledge_published` of the first boot under the
Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

A document head holds no text (`server/knowledge/domain/document_heads.py`). An earlier
build kept each document's text in its head and deleted every published delivery, so the
head was the one Postgres copy a reconcile after a ClickHouse restore owed a document again
from. The step reads every head in key order, a page per transaction, and for each head
committed within the restore horizon whose version owes ClickHouse nothing keeps its text,
sealed, as its publication's copy in `loom.knowledge_published`, which the partition drop
keeps a horizon past the step. Then it stores every head of the page without its text
(`pg_documents.copy_texts`). The boot's seal walks the heads after every one-time step and
finds none holding text, and its rewrite of the tables leaves no page holding the text the
step dropped.

It copies the heads of an erasure saga not completed too, so `unfinished` is unused: that
erasure's Postgres step deletes the scope's copies in the transaction that deletes its
heads. The step clears nothing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from server.core import mode_steps
from server.core.restore_horizon import effective_horizon_minutes
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import pg_documents


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages: the heads past the cursor, up to `mode_steps.PAGE_ROWS` and, past
    the first, `mode_steps.PAGE_BYTES` of stored rows."""
    del ch, unfinished
    keep = timedelta(minutes=effective_horizon_minutes())

    async def page(after: Any) -> mode_steps.Page:
        start = None if after is None else mode_steps.key_of(after)
        found = await pg_documents.text_page(start, mode_steps.PAGE_ROWS)
        keys = mode_steps.page_of(
            ((r["org"], r["namespace"], r["source_uri"]), int(r["size"] or 0)) for r in found
        )
        if not keys:
            return mode_steps.Page(None, None)

        async def insert(conn: Any) -> int:
            return await pg_documents.copy_texts(conn, keys, keep)

        return mode_steps.Page(insert, mode_steps.cursor(keys[-1]))

    return mode_steps.Step(page)

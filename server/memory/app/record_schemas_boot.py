"""The one-time step `heads_copied:record_schemas` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a namespace's record schemas are rows of Postgres
loom.record_schemas (`server/memory/store/pg_record_schemas.py`). The step walks
loom.memory_schemas in key order and writes each name's newest row to Postgres with the
fields of its schema id from loom.memory_schema_fields, every status included. A name
holding text Postgres cannot store gets no Postgres row: it is left in ClickHouse, logged by
its key and counted when the walk ends.

The step clears nothing. Under the Postgres authority no build writes either ClickHouse
table, and a Postgres restore to before the step passed copies them again at the next
boot.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.memory.store import pg_record_schemas, record_schemas

log = logging.getLogger("loom.memory.record_schemas_boot")

# Schema names per page: a page is three ClickHouse reads and one Postgres transaction.
_PAGE = 1000  # not a setting: a one-time copy's page


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages. A record schema holds no memory content and no erasure step
    reaches it, only the org's deletion, which deletes the Postgres rows too, so the rows
    of an unfinished erasure's scope are copied with the rest and `unfinished` is
    unused."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        start = json.loads(after) if after else ("", "", "")
        rows, last = await record_schemas.copy_page(tuple(start), _PAGE, ch=ch)
        kept = []
        for row in rows:
            if pg_record_schemas.storable(row):
                kept.append(row)
                continue
            skipped += 1
            key = tuple(row[c] for c in pg_record_schemas.KEY)
            log.warning(
                "record schemas copy: the key %r holds text Postgres cannot store; left in "
                "ClickHouse",
                key,
            )
        # A boot that resumed the walk counts the pages it read; an earlier boot logged
        # the keys of its own.
        if last is None and skipped:
            log.warning(
                "record schemas copy: %d schema(s) Postgres cannot store left in ClickHouse",
                skipped,
            )

        async def insert(conn: Any) -> int:
            return await pg_record_schemas.copy(conn, kept)

        # JSON text inside the jsonb cursor, since jsonb refuses the escape of a NUL.
        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)

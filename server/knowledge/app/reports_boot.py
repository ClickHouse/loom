"""The one-time step `heads_copied:knowledge_reports` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a knowledge report is a Postgres head
(`server/knowledge/store/pg_reports.py`). The step walks the ClickHouse reports in the
table's key order and copies each report's latest version there, a page per transaction:
the next keys with their sizes, cut at the store's COPY_PAGE_VERSIONS versions and
PAGE_BYTES (a larger report a page alone, `mode_steps.page_of`), then those reports read
FINAL over their key range, each page read and encoded while the page before commits. A
report holding text Postgres cannot store outside its words, or a count past bigint, gets
no head: it is left in ClickHouse, logged by its key, and counted when the walk ends.

The step clears nothing. Under the Postgres authority no build writes the ClickHouse table,
the reports' ClickHouse erasure steps still reach the rows there, and a Postgres restore to
before the step passed copies them again at the next boot.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import pg_reports
from server.knowledge.store import reports as store

log = logging.getLogger("loom.knowledge.reports_boot")


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages. It copies the reports of an unfinished erasure's scope too, an
    abandoned one's included, so `unfinished` is unused: a resumed saga runs
    `pg_reports.delete`, which deletes or clears them in Postgres, and a user's erasure
    keeps the reports they only maintained, so a copy that left them out would lose them."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        keys = await store.copy_keys(tuple(json.loads(after)) if after else ("", "", ""), ch=ch)
        if not keys:
            # A boot that resumed the walk counts the pages it read; an earlier boot logged
            # the keys of its own.
            if skipped:
                log.warning(
                    "reports copy: %d report(s) Postgres cannot store left in ClickHouse",
                    skipped,
                )
            return mode_steps.Page(None, None)
        kept = mode_steps.page_of((key, key.size) for key in keys)
        rows = []
        for row in await store.copy_rows(kept[0], kept[-1], ch=ch):
            if pg_reports.copyable(row):
                rows.append(row)
                continue
            skipped += 1
            log.warning(
                "reports copy: report %r holds text Postgres cannot store or a count past "
                "bigint; left in ClickHouse",
                tuple(str(row[c]) for c in pg_reports.KEY),
            )

        columns = pg_reports.copy_columns(rows)

        async def insert(conn: Any) -> int:
            return await pg_reports.copy(conn, columns)

        # One JSON string: its ASCII escapes let the jsonb cursor hold any text of a key.
        last = json.dumps([kept[-1].org, kept[-1].namespace, kept[-1].report_id])
        return mode_steps.Page(insert, last)

    # A page reads ClickHouse alone, so the next is read while this one commits.
    return mode_steps.Step(page, read_ahead=True)

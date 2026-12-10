"""loom.org_usage's writes: each org's live memories and knowledge sources, counted by the
`org_usage_measure` worker with the ClickHouse authority. `server.core.org_quota` reads
the rows."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.org_usage"

# The live predicates the memory and knowledge stores serve by. Sequentially consistent: a
# replica that has not fetched an acknowledged insert would count it out, and the
# processes drop their tally of it once this count is read.
_COUNTS_SQL = {
    "memories": (
        "SELECT org, count() AS n FROM loom.memory FINAL WHERE tombstoned_at IS NULL "
        "GROUP BY org SETTINGS select_sequential_consistency = 1"
    ),
    "documents": (
        "SELECT org, count() AS n FROM loom.documents FINAL WHERE superseded_at IS NULL "
        "GROUP BY org SETTINGS select_sequential_consistency = 1"
    ),
}
_NOW_SQL = "SELECT now64(3) AS t, toUnixTimestamp64Milli(t) AS ms"
# Sequentially consistent too: an org whose last row a replica lacks would get no zero row.
_LAST_SQL = (
    f"SELECT org, memories, documents FROM {TABLE} FINAL WHERE org != '' "
    "SETTINGS select_sequential_consistency = 1"
)


async def clock(*, ch: _CHClient | None = None) -> tuple[datetime, int]:
    """The ClickHouse server's clock, and in epoch milliseconds: every pass is timed on
    one clock."""
    [row] = await (ch or _default_client()).query_all(_NOW_SQL)
    return row["t"], int(row["ms"])


async def live_counts(unit: str, *, ch: _CHClient | None = None) -> dict[str, int]:
    """org → its live heads of `unit` (`memories` or `documents`)."""
    rows = await (ch or _default_client()).query_all(_COUNTS_SQL[unit])
    return {str(r["org"]): int(r["n"]) for r in rows}


async def last_counts(*, ch: _CHClient | None = None) -> dict[str, tuple[int, int]]:
    """org → (memories, documents) as the last row of each holds them."""
    rows = await (ch or _default_client()).query_all(_LAST_SQL)
    return {str(r["org"]): (int(r["memories"]), int(r["documents"])) for r in rows}


async def write(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One insert, so a reader never sees a pass's row without the orgs it changed."""
    await (ch or _default_client()).insert(
        TABLE, rows, settings={"async_insert": 0, "wait_for_async_insert": 1}
    )

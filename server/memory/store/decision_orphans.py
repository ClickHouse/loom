"""The orphaned decisions of a collection's mirror: one predicate and the statements over
it (docs/architecture/decision-lineage.md, The orphaned purge).

A per-item decision is orphaned when its active record names a scope and no governing item
(`origin_item` emptied once no live item of its list origin is left), while its row stands.
The predicate reads the mirror's decision records and heads, and of the lineage edges only
the orphaned purge's mark: a key whose edge carries it is left out, so a purged set leaves
the count at once. No edge address or source is read, so a decision whose source was
removed, or one a narrowing moved into the mirror, is orphaned by the same test. Under the
Postgres memory authority the statements read ClickHouse's copy of the records and heads,
as the decision cascade does."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_ROWS_SQL, ORPHANED_CAUSE

# The extractor's rows of the bound mirror, in the sort key's order.
_MIRROR: Final = f"org = {{org:String}} AND namespace = {{mirror:String}} AND {EXTRACTOR_ROWS_SQL}"

# Each orphaned decision's key, its standing row's id and when its active record was last
# written: the restamp that emptied its governing item, or its last version.
_ORPHANED: Final = f"""
SELECT r.memory_key AS memory_key, h.memory_id AS memory_id, r.updated_at AS updated_at
FROM (
    SELECT memory_key, updated_at
    FROM loom.memory_records FINAL
    WHERE org = {{org:String}} AND namespace = {{mirror:String}}
      AND schema_name = {{schema:String}} AND status = 'active' AND tombstoned_at IS NULL
      AND identity_agent = {{agent:String}} AND user_id = '-' AND session_id = '-'
      AND JSONExtractString(record_json, 'scope') != ''
      AND JSONExtractString(record_json, 'origin_item') = ''
) AS r
INNER JOIN (
    SELECT memory_key, toString(memory_id) AS memory_id
    FROM loom.memory FINAL
    WHERE {_MIRROR} AND memory_type = 'decision' AND tombstoned_at IS NULL
) AS h ON h.memory_key = r.memory_key
WHERE r.memory_key NOT IN (
    SELECT memory_key FROM loom.decision_sources FINAL
    WHERE {_MIRROR} AND state != 'deleted' AND cause = {{orphaned:String}}
)"""


def _params(org: str, mirror: str) -> dict[str, Any]:
    return {
        "org": org,
        "mirror": mirror,
        "schema": SCHEMA_NAME,
        "agent": EXTRACTOR_AGENT,
        "orphaned": ORPHANED_CAUSE,
    }


async def exists(org: str, mirror: str, *, ch: _CHClient | None = None) -> bool:
    """Whether `mirror` holds an orphaned decision: one row of the predicate, with no sort
    or count; its join and its set of marked keys are still read in full."""
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS found FROM ({_ORPHANED}) LIMIT 1", _params(org, mirror)
    )
    return row is not None


async def count(
    org: str, mirror: str, limit: int, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """How many of the first `limit` orphaned decisions of `mirror`, oldest written first,
    there are, and when the oldest was last written (None for none)."""
    row = await (ch or _default_client()).query_one(
        f"""SELECT count() AS n, minOrNull(updated_at) AS oldest
        FROM ({_ORPHANED}
              ORDER BY updated_at, memory_key
              LIMIT {{limit:UInt32}})""",
        {**_params(org, mirror), "limit": limit},
    )
    return (int(row["n"]), row["oldest"]) if row else (0, None)


async def ids(
    org: str, mirror: str, limit: int, *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The first `limit` orphaned decisions of `mirror` in memory-id order, each as
    (memory id, key)."""
    rows = await (ch or _default_client()).query_all(
        f"{_ORPHANED}\nORDER BY memory_id\nLIMIT {{limit:UInt32}}",
        {**_params(org, mirror), "limit": limit},
    )
    return [(str(r["memory_id"]), str(r["memory_key"])) for r in rows]


__all__ = ["count", "exists", "ids"]

"""The orphaned decisions of a collection's mirror: one predicate and the statements over
it (docs/architecture/decision-lineage.md, The orphaned purge).

A per-item decision is orphaned when its active record names a scope and no governing item
(`origin_item` emptied once no live item of its list origin is left), while its row stands.
The predicate reads the mirror's decision records and heads, and of the lineage edges only
the orphaned purge's mark: a key whose edge carries it is left out, so a purged set leaves
the count at once. No edge address or source is read, so a decision whose source was
removed, or one a narrowing moved or copied into the mirror, is orphaned by the same test.
Under the Postgres memory authority the statements read ClickHouse's copy of the records
and heads, as the decision cascade does. Each scans the mirror by name, and a merged
granule at the edge of its rows can hold rows of a derived shadow sorted beside it, so each
holds the request's store figures back where the org may hold a labelled row
(`request_work.withhold_store_parts_in`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core import request_work
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_ROWS_SQL, ORPHANED_CAUSE

# The extractor's rows of the bound mirror, in the sort key's order.
_MIRROR: Final = f"org = {{org:String}} AND namespace = {{mirror:String}} AND {EXTRACTOR_ROWS_SQL}"

# The mirror's active decision records that name a scope and no governing item: each key,
# and when its record was last written (the restamp that emptied its governing item, or
# its last version).
_UNGOVERNED: Final = """
    SELECT memory_key, updated_at
    FROM loom.memory_records FINAL
    WHERE org = {org:String} AND namespace = {mirror:String}
      AND schema_name = {schema:String} AND status = 'active' AND tombstoned_at IS NULL
      AND identity_agent = {agent:String} AND user_id = '-' AND session_id = '-'
      AND JSONExtractString(record_json, 'scope') != ''
      AND JSONExtractString(record_json, 'origin_item') = ''"""
# The mirror's standing decision rows: each key and its row's id.
_STANDING: Final = f"""
    SELECT memory_key, toString(memory_id) AS memory_id
    FROM loom.memory FINAL
    WHERE {_MIRROR} AND memory_type = 'decision' AND tombstoned_at IS NULL"""
# The keys an edge of which carries the orphaned purge's mark.
_MARKED: Final = f"""
    SELECT memory_key FROM loom.decision_sources FINAL
    WHERE {_MIRROR} AND state != 'deleted' AND cause = {{orphaned:String}}"""
# Restricts each of the three reads to the keys asked.
_OF_KEYS: Final = " AND memory_key IN {keys:Array(String)}"


def _orphaned(keyed: str = "") -> str:
    """Each orphaned decision's key, its standing row's id and when its active record was
    last written, each of the predicate's three reads ending in `keyed`."""
    return f"""
SELECT r.memory_key AS memory_key, h.memory_id AS memory_id, r.updated_at AS updated_at
FROM ({_UNGOVERNED}{keyed}) AS r
INNER JOIN ({_STANDING}{keyed}) AS h ON h.memory_key = r.memory_key
WHERE r.memory_key NOT IN ({_MARKED}{keyed})"""


_ORPHANED: Final = _orphaned()
# The same predicate over the keys a purge confirmed, read again before it marks them.
_ORPHANED_OF_KEYS: Final = _orphaned(_OF_KEYS)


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
    await request_work.withhold_store_parts_in(org)
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS found FROM ({_ORPHANED}) LIMIT 1", _params(org, mirror)
    )
    return row is not None


async def count(
    org: str, mirror: str, limit: int, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """How many of the first `limit` orphaned decisions of `mirror`, oldest written first,
    there are, and when the oldest was last written (None for none)."""
    await request_work.withhold_store_parts_in(org)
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
    await request_work.withhold_store_parts_in(org)
    rows = await (ch or _default_client()).query_all(
        f"{_ORPHANED}\nORDER BY memory_id\nLIMIT {{limit:UInt32}}",
        {**_params(org, mirror), "limit": limit},
    )
    return [(str(r["memory_id"]), str(r["memory_key"])) for r in rows]


async def still_orphaned(
    org: str, mirror: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The keys of `keys` the predicate holds now: one relisted, written again, deleted or
    marked since the set was read is left out. The keys are bound a slice at a time, each
    slice within one form field (`query_all_sliced`): each key is judged on its own, so a
    slice answers what the whole set would."""
    rows = await query_all_sliced(
        ch or _default_client(),
        _ORPHANED_OF_KEYS,
        {**_params(org, mirror), "keys": list(keys)},
        "keys",
    )
    return [str(r["memory_key"]) for r in rows]


__all__ = ["count", "exists", "ids", "still_orphaned"]

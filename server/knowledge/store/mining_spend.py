"""`loom.decision_mining_spend`: what decision mining spent per source, UTC day and kind,
and what re-deriving decisions after a removal spent per source and removal
(`server.knowledge.app.mining_budget` and `server.memory.app.decision_rederive` write it;
`mining_budget` reads it;
docs/features/knowledge.md#mining-decisions).

A SummingMergeTree over `(spent_usd, calls)`: each write adds one document's spend as a row
of its own, and every read sums, since the rows of one key merge in the background. It
holds sums only, never an address or a text, and leaves 400 days after its day.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Final

from server.core.repo_base import _CHClient, _default_client, query_all_sliced

TABLE: Final = "loom.decision_mining_spend"
# What a row's spend paid for: the extraction's model calls, the calls that place a
# mined decision among the stored ones, and the calls that state a decision version again
# from its remaining sources after a privacy removal (`removal_id` names the removal).
MINING: Final = "mining"
LINEAGE: Final = "lineage"
REDERIVE: Final = "rederive"
# The kinds a source's daily mining budget counts.
BUDGETED: Final = (MINING, LINEAGE)


async def add(
    org: str,
    namespace: str,
    source_id: str,
    day: date,
    spends: Mapping[str, tuple[float, int]],
    *,
    removal_id: str = "",
    ch: _CHClient | None = None,
) -> None:
    """Add each kind's USD and model calls of `spends` to the source's spend of `day`
    (UTC), for the removal `removal_id` ('' for none): a row a kind, in one insert. No
    kind, no write."""
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "source_id": source_id,
                "day": day,
                "kind": kind,
                "removal_id": removal_id,
                "spent_usd": float(usd),
                "calls": int(calls),
            }
            for kind, (usd, calls) in spends.items()
        ],
    )


async def for_day(
    org: str, sources: Sequence[tuple[str, str]], day: date, *, ch: _CHClient | None = None
) -> dict[str, float]:
    """source id -> what the budget counts of its spend on `day` (UTC), for each of
    `sources` (namespace, source id) that spent any: one statement for a form field's worth
    of them, within their namespaces' ranges of the sort key. No source, no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT toString(source_id) AS sid, sum(spent_usd) AS spent "
        f"FROM {TABLE} WHERE org = {{org:String}} "
        "AND (namespace, source_id) IN {keys:Array(Tuple(String, UUID))} "
        "AND day = {day:Date} AND kind IN {kinds:Array(String)} "
        "GROUP BY source_id",
        {"org": org, "keys": sorted(set(sources)), "day": day, "kinds": list(BUDGETED)},
        "keys",
    )
    return {str(r["sid"]): float(r["spent"]) for r in rows}


__all__ = ["BUDGETED", "LINEAGE", "MINING", "REDERIVE", "TABLE", "add", "for_day"]

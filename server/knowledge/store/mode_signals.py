"""The reads of a namespace's indexed copies that mode advice counts
(docs/architecture/source-contract.md#mode-advice): the requests that read each source's
copies over a window, from both receipt tables. One statement a namespace a day; the
spend is `catalog.source_costs` and the live legs `audit_reads.leg_signals`."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.repo_base import _CHClient, _default_client

# The receipts of one table that name a source of the namespace, its indexed leg alone:
# a live leg's receipt is a read of the upstream, which the live-leg rows count.
_RECEIPTS_ARM = (
    "SELECT source_id, request_id FROM {table}"
    " WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    " AND ts >= now() - toIntervalDay({{days:UInt16}})"
    " AND leg = 'indexed' AND source_id IN {{ids:Array(String)}}"
)
READS_SQL = (
    "SELECT source_id, uniq(request_id) AS reads FROM ("
    + _RECEIPTS_ARM.format(table="loom.read_receipts")
    + " UNION ALL "
    + _RECEIPTS_ARM.format(table="loom.read_receipts_private")
    + ") GROUP BY source_id LIMIT {n:UInt32}"
)


async def source_reads(
    org: str,
    namespace: str,
    source_ids: Sequence[str],
    *,
    days: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """{source id: requests that read its indexed copies} of `source_ids` in `namespace`
    over the last `days`; a source no request read is absent. The receipts' sort key
    starts `(org, namespace)` and holds no source, so the read scans the namespace's
    receipts in the window, filtered by the source id's bloom index."""
    wanted = sorted(set(source_ids))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        READS_SQL,
        params={"org": org, "ns": namespace, "days": days, "ids": wanted, "n": len(wanted)},
    )
    return {str(r["source_id"]): int(r["reads"]) for r in rows}

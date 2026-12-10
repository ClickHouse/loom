"""org_usage_measure — counts every org's live memories and live knowledge sources into
loom.org_usage, with the ClickHouse authority and only while some org limit is set
(`server.core.org_quota`; docs/architecture/org-quotas.md).

A pass notes the ClickHouse clock T, runs one grouped count per unit, and writes in one
insert a row at T for each org that holds a live head, a zero row for each org whose last
row held some, and the pass row (org ''), which tells every process that each other org
holds none as of T. Every process then drops the heads it admitted before T from its
tally. Every counted org is written each pass, so of two passes that overlap the newer
version wins for every org it counted, and an org row left by the older one can only be
an org the newer one found empty: counted high until the next pass, never low.
"""

from __future__ import annotations

from server.core import org_quota
from server.identity.store import org_usage
from server.workers.status import record_pass

WORKER = "org_usage_measure"


async def run_pass() -> int:
    """The number of org rows written."""
    if not org_quota.measure_mode() or not org_quota.limits_set():
        return 0
    with record_pass(WORKER) as rec:
        at, version = await org_usage.clock()
        memories = await org_usage.live_counts(org_quota.MEMORIES)
        documents = await org_usage.live_counts(org_quota.DOCUMENTS)
        last = await org_usage.last_counts()
        had_heads = {org for org, counts in last.items() if counts != (0, 0)}
        rows = [{"org": org_quota.PASS_ROW, "memories": 0, "documents": 0}]
        for org in sorted(memories.keys() | documents.keys() | had_heads):
            rows.append(
                {"org": org, "memories": memories.get(org, 0), "documents": documents.get(org, 0)}
            )
        await org_usage.write([{**r, "measured_at": at, "version": version} for r in rows])
        rec.outcome = {"orgs": len(memories.keys() | documents.keys()), "written": len(rows) - 1}
    return len(rows) - 1

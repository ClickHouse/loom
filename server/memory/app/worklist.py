"""A namespace's worklist: the live rows that wait for a person's decision, by kind,
most served key first.

Three statements make one answer: the ranking read, the listed rows' own usage totals,
and, when no listed row was served, one probe for whether the namespace recorded any
served read in the window. A failed statement fails the call: a list ordered without its
counts would be a wrong answer. Nothing is written.
"""

from __future__ import annotations

from datetime import timedelta

from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import ReadFilters
from server.memory.domain.worklist import KINDS, Listed, Waiting
from server.memory.store import served, usage
from server.memory.store import worklist as store
from server.memory.store.lifecycle import served_rows


async def waiting(
    org: str, namespace: str, window_days: int, limit: int, scope: ReadFilters
) -> Waiting:
    """At most `limit` waiting rows of each kind, in kind order, with each kind's whole
    count. The window is `window_days` UTC days, today included."""
    # The served rows' `day` is the UTC date the server wrote; the cutoff is bound in it
    # too, whatever the ClickHouse server's own zone.
    since = naive_utc_now().date() - timedelta(days=window_days)
    ranked = await store.ranked(org, namespace, since, limit, scope=scope)
    totals = {k.kind: 0 for k in KINDS}
    for r in ranked:
        totals[str(r["kind"])] = int(r["total"])
    # After the limit: a row whose head the Postgres authority no longer serves at this
    # version leaves the list and stays in its kind's count.
    listed = await served_rows(ranked)
    totals_by_id = await usage.used_harm_totals(org, namespace, [str(r["id"]) for r in listed])
    # A served count on any ranked row shows the namespace records served reads; with
    # none, the probe tells an unserved list from a namespace that records nothing.
    recorded = any(int(r["served_count"]) > 0 for r in ranked) or await served.any_served(
        org, namespace, since
    )
    items: list[Listed] = []
    for k in KINDS:
        for r in listed:
            if r["kind"] != k.kind:
                continue
            used, harm = totals_by_id.get(str(r["id"]), (0, 0))
            items.append(
                Listed(
                    kind=k.kind,
                    memory_key=str(r["memory_key"]),
                    memory_id=str(r["id"]),
                    version=int(r["version"]),
                    agent=str(r["agent"]),
                    user_id=str(r["user_id"]),
                    session_id=str(r["session_id"]),
                    source_class=str(r["source_class"]),
                    sensitivity=str(r["sensitivity"]),
                    updated_at=r["updated_at"],
                    verified_by=str(r["verified_by"]),
                    verified_at=r["verified_at"],
                    served_count=int(r["served_count"]),
                    served_agents=int(r["served_agents"]),
                    last_served_at=r["last_served_at"],
                    used_count=used,
                    harm_count=harm,
                )
            )
    return Waiting(totals=totals, items=items, served_recorded=recorded)

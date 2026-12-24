"""Full source-scoped membership replacement, written only under crawl publication guards.
Each publication holds the source's whole membership set, so it writes the source's
over-cap row (`group_cap`) in the same insert, and no publication tombstones it."""

from __future__ import annotations

from datetime import datetime

from server.core import governance_journal
from server.core.ch import own_write_reads, query_tag
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.group_cap import CAP_GROUP, cap_members, member_counts
from server.knowledge.domain.source_crawl import Expansion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.group_members import GROUPS, membership_row, version_for


async def groups(
    source: KnowledgeSource,
    expansion: Expansion,
    started: datetime,
    *,
    maximum: int,
    cap: int,
    ch: _CHClient | None = None,
) -> None:
    """Write the groups `expansion` reaches as the source's memberships read at `started`,
    tombstone at most `maximum` live groups it no longer reaches, and write the source's
    over-cap row: the members in more than `cap` of its groups."""
    with query_tag("knowledge.crawl.groups"):
        if type(maximum) is not int or maximum <= 0 or not source.mirror:
            raise ValueError("crawl membership bounds refused")
        client = ch or _default_client()
        found = dict(expansion.groups)
        if len(found) > maximum:
            raise ValueError("crawl membership bound exceeded")
        params = {"org": source.org, "ns": source.mirror, "id": source.source_id}
        with own_write_reads():
            # Live groups this turn no longer reaches, at most `maximum` a turn, so the
            # bound on what a turn writes does not depend on what earlier turns stored.
            stale = await client.query_all(
                f"SELECT `group` FROM {GROUPS} FINAL WHERE org = {{org:String}} "
                "AND namespace = {ns:String} AND source_id = {id:String} AND NOT deleted "
                "AND `group` != {cap_group:String} AND `group` NOT IN {found:Array(String)} "
                "LIMIT {limit:UInt32}",
                params={
                    **params,
                    "cap_group": CAP_GROUP,
                    "found": sorted(found),
                    "limit": maximum + 1,
                },
            )
        gone = {str(row["group"]) for row in stale[:maximum]}
        names = set(found) | gone
        if not names:
            return
        # One version past every row of this source is past each group's own newest row.
        version = await version_for(source.org, source.mirror, source.source_id, ch=client)
        rows = [
            membership_row(
                source,
                group,
                found.get(group, ()),
                started,
                version,
                deleted=group not in found,
            )
            for group in sorted(names)
        ]
        over = cap_members(member_counts(found.values()), cap)
        rows.append(membership_row(source, CAP_GROUP, over, started, version))
        await governance_journal.governed_write(GROUPS, rows, lambda: client.insert(GROUPS, rows))
        if len(stale) > maximum:
            # The rest are tombstoned by the next turns; until then no listing completes.
            raise ValueError("crawl membership has stale groups left")

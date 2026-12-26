"""The statements of an identity turn on `loom.knowledge_group_members`: the source's
groups as one page sent them, whether the source holds its over-cap row, the groups a
complete turn did not send, and the readers in more of the source's groups than the
cap. Each row is keyed by (org, mirror, source id, group) and replaced by a higher
version; the source's over-cap row is its group `CAP_GROUP`. A crawl publication
(`crawl_publication`) writes the same table with this module's version and rows."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, Protocol

from server.core import governance_journal
from server.core.ch import decision_reads, own_write_reads, query_tag
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import DIRECT_SOURCE_ID

GROUPS = "loom.knowledge_group_members"
# The members as a mirror read compares them: the expression the table's bloom filter index
# `members_spelled_bloom` holds, which a term must repeat to use it.
MEMBER_SPELLINGS = "arrayMap(m -> lowerUTF8(trimBoth(m)), members)"
# Sent, not left to the server's defaults, for the FINAL read by member.
_BY_MEMBER_SETTINGS = {
    "use_skip_indexes_if_final": 1,  # FINAL reads no skip index without it
    "use_skip_indexes_if_final_exact_mode": 1,  # FINAL sees every version of a kept key
}
# The longest the over-cap count may run: it scans every membership of the source.
OVER_CAP_SECONDS = 60  # not a setting: bounds the last page of an identity turn


class Keyed(Protocol):
    """What membership rows are keyed by: a source (`KnowledgeSource`, in its mirror), or the
    org identity source's org-wide key."""

    @property
    def org(self) -> str: ...
    @property
    def mirror(self) -> str: ...
    @property
    def source_id(self) -> str: ...
    @property
    def name(self) -> str: ...


def membership_row(
    src: Keyed,
    group: str,
    members: Sequence[str],
    read_at: datetime,
    version: int,
    *,
    deleted: bool = False,
) -> dict[str, Any]:
    """One whole membership row of `src`, under its key: every column of the table."""
    return {
        "org": src.org,
        "namespace": src.mirror,
        "source_id": src.source_id,
        "group": group,
        "name": src.name,
        "members": list(members),
        "read_at": read_at,
        "deleted": deleted,
        "version": version,
    }


async def version_for(org: str, mirror: str, source_id: str, *, ch: _CHClient | None = None) -> int:
    """One version past every row of the source, so it replaces each group's newest."""
    return await next_version(
        ch or _default_client(),
        GROUPS,
        {"org": org, "namespace": mirror, "source_id": source_id},
    )


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write `rows`, each a whole membership row, through the governance journal, committed
    before this returns, so the next read on any replica finds them."""
    if not rows:
        return
    client = ch or _default_client()
    await governance_journal.governed_write(
        GROUPS, rows, lambda: client.insert(GROUPS, rows, settings=committed_insert_settings())
    )


async def holds_cap(org: str, mirror: str, source_id: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the source holds a live over-cap row."""
    client = ch or _default_client()
    with query_tag("knowledge.identity.groups"), decision_reads(), own_write_reads():
        rows = await client.query_all(
            f"SELECT count() AS n FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND source_id = {id:String} "
            "AND `group` = {cap_group:String} AND NOT deleted",
            params={"org": org, "ns": mirror, "id": source_id, "cap_group": CAP_GROUP},
        )
    return bool(rows and int(rows[0]["n"]))


async def older_than(
    org: str,
    mirror: str,
    source_id: str,
    before: datetime,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """Up to `limit` live groups of the source read before `before`, by name; never the
    over-cap row. A complete identity turn retires them: it did not send them."""
    client = ch or _default_client()
    with query_tag("knowledge.identity.retire"), decision_reads(), own_write_reads():
        rows = await client.query_all(
            f"SELECT `group` FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND source_id = {id:String} "
            "AND `group` != {cap_group:String} AND NOT deleted "
            "AND read_at < {before:DateTime64(3, 'UTC')} "
            "ORDER BY `group` LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": mirror,
                "id": source_id,
                "cap_group": CAP_GROUP,
                "before": before,
                "limit": limit,
            },
        )
    return [str(row["group"]) for row in rows]


async def over_cap_members(
    org: str,
    mirror: str,
    source_id: str,
    *,
    cap: int,
    bound: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """Up to `bound` members of more than `cap` of the source's live groups, by address."""
    client = ch or _default_client()
    with query_tag("knowledge.identity.group_cap"), decision_reads(), own_write_reads():
        rows = await client.query_all(
            f"SELECT m AS email FROM {GROUPS} FINAL ARRAY JOIN members AS m "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_id = {id:String} "
            "AND `group` != {cap_group:String} AND NOT deleted "
            "GROUP BY m HAVING count() > {cap:UInt32} ORDER BY m LIMIT {bound:UInt32}",
            params={
                "org": org,
                "ns": mirror,
                "id": source_id,
                "cap_group": CAP_GROUP,
                "cap": cap,
                "bound": bound,
            },
            settings={"max_execution_time": OVER_CAP_SECONDS},
        )
    return [str(row["email"]) for row in rows]


async def groups_naming(
    org: str, emails: Collection[str], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The (source id, group) of every live group of the org whose current membership row
    names one of `emails` (lower-cased), each member compared with its spaces trimmed and
    lower-cased as a mirror read compares it (`source_access.group_members`): the
    upstream groups a reader's principals carry, the org identity source's among them.
    Read by member across the org's mirrors through the members' bloom filter index on
    that spelling, which skips the granules of the org's rows that name none of `emails`,
    past every committed write, and not capped: a reader in more groups than
    `knowledge_identity_max_groups_per_reader` keeps them all. The over-cap rows and the
    org identity source's direct rows are left out."""
    wanted = sorted({e.lower() for e in emails})
    if not wanted:
        return []
    client = ch or _default_client()
    with query_tag("knowledge.access.principals"), decision_reads(), own_write_reads():
        rows = await client.query_all(
            f"SELECT DISTINCT source_id, `group` FROM {GROUPS} FINAL WHERE org = {{org:String}} "
            f"AND hasAny({MEMBER_SPELLINGS}, {{emails:Array(String)}}) "
            "AND NOT deleted AND `group` != {cap_group:String} AND source_id != {direct:String}",
            params={
                "org": org,
                "cap_group": CAP_GROUP,
                "direct": DIRECT_SOURCE_ID,
                "emails": wanted,
            },
            settings=_BY_MEMBER_SETTINGS,
        )
    return [(str(r["source_id"]), str(r["group"])) for r in rows]

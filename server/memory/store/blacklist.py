"""Repository for loom.blacklist ("Refuse" patterns).

Three scopes: global (org='*', namespace='*'), org-wide (org=<org>,
namespace='*'), and namespace (both set). The list-by-scope SQL has
to encode all three lookup shapes; centralizing here keeps the
predicates in one place.

Soft-delete via tombstoned_at; an ALTER UPDATE flips it. The in-process
cache and when it refreshes live in server.memory.app.blacklist_guard; the
statements it runs (the active patterns, the version watermark) are here. A pattern's
refusals are counted apart, by the org and namespace of the refused write
(loom.blacklist_hits), so a listing counts only those in the namespaces its caller reads.
Those, the lookup by id and a scope's regexes are decision statements
(docs/architecture/clickhouse.md, "Decision statements"): a pattern one leaves
out refuses nothing, or is one a remove cannot find.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import governance_journal
from server.core.ch import decision_reads
from server.core.ch_writes import async_insert_settings
from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.blacklist"
HITS_TABLE = "loom.blacklist_hits"


async def insert_row(
    row: dict[str, Any],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Insert one blacklist pattern. async_insert=0 so the next list
    sees the new row."""
    client = ch or _default_client()
    await governance_journal.governed_write(
        TABLE,
        [row],
        lambda: client.insert(
            TABLE, [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
        ),
    )


async def list_for_scope(
    org: str,
    namespace: str,
    *,
    scope: str | None = None,
    limit: int = 100,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """List blacklist patterns visible to (org, namespace).

    `scope=None` returns every pattern that applies (namespace +
    org-wide + global). Specific scope strings filter exact match.
    """
    ch = ch or _default_client()
    if scope is None:
        where = (
            "((org = {org:String} AND namespace = {ns:String}) "
            "OR (org = {org:String} AND namespace = '*') "
            "OR (org = '*' AND namespace = '*'))"
        )
    elif scope == "global":
        where = "scope = 'global'"
    elif scope == "org":
        where = "org = {org:String} AND scope = 'org'"
    else:
        where = "org = {org:String} AND namespace = {ns:String} AND scope = 'namespace'"
    return await ch.query_all(
        f"""
        SELECT pattern_id, org, namespace, pattern, pattern_type, scope,
               reason, created_by, created_at
        FROM loom.blacklist FINAL
        WHERE tombstoned_at IS NULL AND {where}
        ORDER BY created_at DESC
        LIMIT {{lim:UInt32}}
        """,
        params={"org": org, "ns": namespace, "lim": int(limit)},
    )


async def add_hits(
    org: str,
    namespace: str,
    pattern_id: str,
    n: int,
    at: datetime,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Count `n` refusals by `pattern_id` of writes into (`org`, `namespace`), the last at
    `at`: one row, which the table's merges add to the key's others."""
    client = ch or _default_client()
    await client.insert(
        HITS_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "pattern_id": pattern_id,
                "hits": int(n),
                "last_hit_at": at,
            }
        ],
        settings=async_insert_settings(background=True),
    )


async def hit_totals(
    pattern_ids: Sequence[str],
    *,
    org: str | None = None,
    where: str = "",
    params: Mapping[str, Any] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each of `pattern_ids`' refusals, by pattern id: how many (`hit_count`) and when the
    latest was counted (`last_hit`); a pattern nothing refused is left out. With `org`, the
    refusals of writes into its namespaces that `where` admits (an org scope's filter over
    `namespace`, bound in `params`); without, those of every org, for a reader of the whole
    deployment."""
    if not pattern_ids:
        return {}
    client = ch or _default_client()
    bound: dict[str, Any] = {**(params or {}), "pids": list(pattern_ids)}
    head = ""
    if org is not None:
        head, bound["org"] = "org = {org:String} AND ", org
    rows = await client.query_all(
        f"""
        SELECT pattern_id, sum(hits) AS hit_count, max(last_hit_at) AS last_hit
        FROM loom.blacklist_hits
        WHERE {head}pattern_id IN {{pids:Array(UUID)}}{where}
        GROUP BY pattern_id
        LIMIT {{lim:UInt32}}
        """,
        params={**bound, "lim": len(pattern_ids)},
    )
    return {str(r["pattern_id"]): r for r in rows}


async def find_active_pattern(
    pattern_id: str,
    *,
    org: str | None = None,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """Look up a live pattern by id, optionally restricted to one org.

    Returns the row's org, namespace and scope with the id: the caller's
    authority to remove or sweep a pattern is decided from the row's own
    scope, never from which lookup found it. Global rows carry org='*';
    pass ``org="*"`` to look up only those.
    """
    ch = ch or _default_client()
    where = ["pattern_id = {pid:UUID}", "tombstoned_at IS NULL"]
    params: dict[str, Any] = {"pid": pattern_id}
    if org is not None:
        where.append("org = {org:String}")
        params["org"] = org
    with decision_reads():
        return await ch.query_one(
            f"""
            SELECT pattern_id, org, namespace, scope, pattern, pattern_type
            FROM loom.blacklist FINAL
            WHERE {" AND ".join(where)}
            LIMIT 1
            """,
            params=params,
        )


async def tombstone_pattern(
    found: Mapping[str, Any],
    when: datetime,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Soft-delete the pattern `find_active_pattern` found via ALTER UPDATE. mutations_sync=2
    so the next list call doesn't see the row. The found row is the stored one the journal
    compares: it is live, so its lift widens whenever it was read."""
    client = ch or _default_client()
    await governance_journal.governed_write(
        TABLE,
        [found],
        lambda: client.execute(
            """
            ALTER TABLE loom.blacklist
            UPDATE tombstoned_at = {ts:DateTime}
            WHERE pattern_id = {pid:UUID}
            SETTINGS mutations_sync=2
            """,
            params={"pid": str(found["pattern_id"]), "ts": when},
        ),
        sets={"tombstoned_at": when},
        stored=[found],
    )


async def active_patterns(
    *, orgs: Sequence[str] | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every non-tombstoned pattern, or only those stored under `orgs` ('*' for the global
    ones), oldest first, ties by id, so every replica reads them in one order (the cache
    orders them by scope precedence)."""
    ch = ch or _default_client()
    with decision_reads():
        if orgs is None:
            return await ch.query_all(
                """
                SELECT pattern_id, org, namespace, pattern, pattern_type, scope, reason
                FROM loom.blacklist FINAL
                WHERE tombstoned_at IS NULL
                ORDER BY created_at ASC, pattern_id ASC
                """,
            )
        return await ch.query_all(
            """
            SELECT pattern_id, org, namespace, pattern, pattern_type, scope, reason
            FROM loom.blacklist FINAL
            WHERE tombstoned_at IS NULL AND org IN {orgs:Array(String)}
            ORDER BY created_at ASC, pattern_id ASC
            """,
            params={"orgs": list(orgs)},
        )


async def scope_regexes(
    scope: str, org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The live regex patterns stored at exactly this scope."""
    ch = ch or _default_client()
    with decision_reads():
        rows = await ch.query_all(
            """
            SELECT pattern FROM loom.blacklist FINAL
            WHERE tombstoned_at IS NULL AND pattern_type = 'regex'
              AND scope = {scope:String} AND org = {org:String} AND namespace = {ns:String}
            """,
            params={"scope": scope, "org": org, "ns": namespace},
        )
    return [str(r["pattern"]) for r in rows]


async def version_watermark(*, ch: _CHClient | None = None) -> tuple[int, int]:
    """(rows, sum of versions) over the watermark table's unmerged rows. Every
    add/remove inserts a row with a fresh version, so the pair moves on every
    change whichever writer's clock is ahead; a background merge collapsing
    rows moves it too, which only costs one extra refresh."""
    ch = ch or _default_client()
    with decision_reads():
        row = await ch.query_one(
            "SELECT count() AS n, sum(version) AS s FROM loom.blacklist_version"
        )
    if not row:
        return (0, 0)
    return (int(row.get("n") or 0), int(row.get("s") or 0))


async def insert_version(version: int, *, updated_by: str, ch: _CHClient | None = None) -> None:
    """Append one watermark row. No read first: two concurrent bumps write two
    distinct rows."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.blacklist_version",
        [{"singleton": 0, "version": int(version), "updated_by": updated_by}],
    )

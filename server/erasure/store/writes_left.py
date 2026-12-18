"""The memories a person wrote under their own account, by namespace: what a user erasure
leaves, since its scope is the rows filed under the user id and a person's own writes are
filed under another one, usually `-`. A deleted (tombstoned) memory counts: its row and
its versions keep the text until an erasure deletes them.

A row is the person's when its writer (`actor`), its kind prefix stripped and lower-cased,
is one of `writers`: the user's spellings, and the subjects of the tokens the person made
(`predicates.names_user`).
"""

from __future__ import annotations

from typing import Any

from server.core import pg
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.exports import Shown
from server.erasure.store.predicates import PRINCIPAL_KINDS, names_user

# The namespaces one answer lists; one more is read to say the list is cut.
NAMESPACES_MAX = 100  # not a setting: the wire contract


async def memories_written_left(
    org: str,
    user_id: str,
    writers: list[str],
    *,
    shown: Shown,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, int]], bool]:
    """(namespace, memories) for each namespace `shown` shows that holds a memory one of
    `writers` (lower-cased) wrote and filed under another user id, deleted ones included,
    by name, at most `NAMESPACES_MAX`; and whether more namespaces hold one. Under the
    Postgres authority its heads are read, so a write ClickHouse has not received is
    counted."""
    if pg.enabled():
        rows = await _pg_counts(org, user_id, writers, shown)
    else:
        ch = ch or _default_client()
        shown_sql, shown_params = shown.clause()
        rows = await ch.query_all(
            f"""
            SELECT namespace, count() AS n
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND user_id != {{uid:String}}
              AND {names_user("actor")}{shown_sql}
            GROUP BY namespace
            ORDER BY namespace
            LIMIT {{lim:UInt64}}
            """,
            params={
                "org": org,
                "uid": user_id,
                "spellings": writers,
                "lim": NAMESPACES_MAX + 1,
                **shown_params,
            },
        )
    counts = [(str(r["namespace"]), int(r["n"])) for r in rows]
    return counts[:NAMESPACES_MAX], len(counts) > NAMESPACES_MAX


async def _pg_counts(
    org: str, user_id: str, writers: list[str], shown: Shown
) -> list[dict[str, Any]]:
    if pg.unstorable((org, user_id)):
        return []
    shown_sql, shown_args = shown.pg_clause(5)
    return [
        dict(r)
        for r in await pg.fetch(
            "SELECT namespace, count(*) AS n FROM loom.memory_current "
            "WHERE org = $1 AND user_id <> $2 "
            f"AND lower(regexp_replace(row->>'actor', '{PRINCIPAL_KINDS}', '')) = ANY($3)"
            f"{shown_sql} GROUP BY namespace ORDER BY namespace LIMIT $4",
            org,
            user_id,
            [w for w in writers if not pg.unstorable(w)],
            NAMESPACES_MAX + 1,
            *shown_args,
        )
    ]

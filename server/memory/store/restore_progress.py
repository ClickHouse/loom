"""Recover version-level witnesses written by the authoritative restore insert."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from server.core import pg
from server.core.errors import PreconditionFailedError
from server.core.repo_base import _CHClient
from server.memory.store.pg_memory import MEMORY_ROW, SEARCHED


async def committed_versions(
    ch: _CHClient,
    org: str,
    namespace: str,
    mutation: str,
    expected: list[tuple[str, int]],
    *,
    conn: Any = None,
) -> set[int]:
    if not expected:
        return set()
    if pg.enabled():
        fetch = conn.fetch if conn is not None else pg.fetch
        rows = await fetch(
            """
            SELECT r.version, r.row IS NULL AS cleared FROM loom.memory_revisions r
            JOIN unnest($3::uuid[], $4::bigint[]) AS expected(memory_id, version)
              ON r.memory_id = expected.memory_id AND r.version = expected.version
            WHERE r.org = $1 AND r.namespace = $2
              AND (r.row->>'restore_mutation_id' = $5 OR r.row IS NULL)
            """,
            org,
            namespace,
            [UUID(memory_id) for memory_id, _ in expected],
            [version for _, version in expected],
            mutation,
        )
        # Payload cleanup retains the version identity but removes the restore marker.
        if any(row.get("cleared", False) for row in rows):
            raise PreconditionFailedError("Restore commit evidence was removed by history cleanup")
    else:
        # The raw insert and the materialized history can both witness the write.
        # A lost materialized-view acknowledgement does not hide a surviving raw version.
        rows = await ch.query_all(
            """
            SELECT version FROM loom.memory
            WHERE org = {org:String} AND namespace = {ns:String}
              AND (memory_id, version) IN {expected:Array(Tuple(UUID, UInt64))}
              AND restore_mutation_id = {mutation:String}
            UNION ALL
            SELECT version FROM loom.memory_versions
            WHERE org = {org:String} AND namespace = {ns:String}
              AND (memory_id, version) IN {expected:Array(Tuple(UUID, UInt64))}
              AND restore_mutation_id = {mutation:String}
            SETTINGS select_sequential_consistency = 1
            """,
            params={"org": org, "ns": namespace, "expected": expected, "mutation": mutation},
        )
    return {int(row["version"]) for row in rows}


async def publication_pending(org: str, namespace: str, mutation: str) -> bool:
    if not pg.enabled():
        return False
    return bool(
        await pg.fetchval(
            """
        SELECT EXISTS (
            SELECT 1 FROM loom.memory_revisions r
            JOIN loom.memory_deliveries d USING (org, namespace, seq)
            WHERE r.org = $1 AND r.namespace = $2
              AND r.row->>'restore_mutation_id' = $3 AND d.targets & $4::integer <> 0
        )
        """,
            org,
            namespace,
            mutation,
            SEARCHED,
        )
    )


async def captured_publication_pending(org: str, namespace: str) -> bool:
    if not pg.enabled():
        return False
    return bool(
        await pg.fetchval(
            """
        SELECT EXISTS (
            SELECT 1 FROM loom.memory_deliveries d
            JOIN loom.memory_revisions r USING (org, namespace, seq)
            WHERE d.org = $1 AND d.namespace = $2 AND d.targets & $3::integer <> 0
              AND r.row->>'tombstoned_at' IS NULL
              AND r.row->>'capture_origin' IN ('claude-code', 'codex')
        )
        """,
            org,
            namespace,
            MEMORY_ROW,
        )
    )

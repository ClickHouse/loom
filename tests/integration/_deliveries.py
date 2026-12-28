"""The deliveries a Postgres commit leaves for the publication lanes."""

from __future__ import annotations

from typing import Any

from tests.integration._eventually import eventually


async def published(pg_conn: Any, org: str, ns: str | None = None) -> None:
    """Wait until every delivery of `org`, or of its namespace `ns`, has landed: a
    memory.set may answer at its commit, and the server's publication lanes send it
    within a pass or two."""

    async def landed() -> bool:
        owed = await pg_conn.fetchval(
            "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 "
            "AND ($2::text IS NULL OR namespace = $2) AND NOT settled",
            org,
            ns,
        )
        return owed == 0

    await eventually(landed, description="the org's deliveries published")

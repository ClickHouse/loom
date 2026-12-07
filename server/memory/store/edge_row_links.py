"""Reads and deletes over `loom.entity_edge_rows` (which row and value named each pair
of entities). The entity projection inserts the links in its own module."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.ch_params import chunks

# (memory_id, content_sha256, entity_a, entity_b)
Link = tuple[str, str, str, str]


async def pairs_at(
    ch: Any, *, org: str, namespace: str, memory_id: str, content_sha256: str
) -> list[tuple[str, str]]:
    """The pairs linked to one value of one row."""
    rows = await ch.query_all(
        """
        SELECT DISTINCT entity_a, entity_b
        FROM loom.entity_edge_rows
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id = {id:UUID} AND content_sha256 = {sha:String}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "id": memory_id, "sha": content_sha256},
    )
    return sorted((str(r["entity_a"]), str(r["entity_b"])) for r in rows)


async def delete_links(ch: Any, *, org: str, namespace: str, links: Sequence[Link]) -> None:
    """Delete `links`. Parameters only: a mutation with a subquery is refused on a
    replicated table."""
    for part in chunks(list(links)):
        await ch.execute(
            """
            DELETE FROM loom.entity_edge_rows
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_id IN {ids:Array(UUID)}
              AND (toString(memory_id), toString(content_sha256), entity_a, entity_b)
                  IN {links:Array(Tuple(String, String, String, String))}
            """,
            params={
                "org": org,
                "ns": namespace,
                "ids": sorted({memory_id for memory_id, *_ in part}),
                "links": part,
            },
        )

"""`loom.entity_type_rows`: the accepted type an extraction gave an entity in one memory
row. The entity projection builds the rows (`projections.write_entity_types`)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from server.core.ch_params import chunks
from server.core.ch_writes import async_insert_settings
from server.memory.domain.temporal_sql import GRAPH_HOLDER_SQL


async def insert_rows(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Insert type rows; a replay's repeat collapses in the ReplacingMergeTree."""
    await ch.insert("loom.entity_type_rows", list(rows), settings=async_insert_settings())


async def entity_types(
    ch: Any, *, org: str, namespace: str, entities: Collection[str], accepted: Collection[str]
) -> dict[str, str]:
    """The type of each of `entities` that has one: of the `accepted` types, the one the
    most distinct rows gave it, the first by name on a tie. A row counts while it holds
    the value that gave the type and may hold graph facts (`GRAPH_HOLDER_SQL`, the test
    the row's triples are read through): a delete, a revision, a retirement, an expiry or
    a 'high' relabel stops its vote, and a restore of that value brings it back."""
    if not entities or not accepted:
        return {}
    best: dict[str, tuple[int, str]] = {}
    for part in chunks(sorted(set(entities))):
        rows = await ch.query_all(
            f"""
            SELECT entity, entity_type, uniqExact(memory_id) AS rows
            FROM loom.entity_type_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND entity IN {{entities:Array(String)}}
              AND entity_type IN {{accepted:Array(String)}}
              AND (memory_id, content_sha256) IN (
                  SELECT memory_id, content_sha256 FROM loom.memory FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND {GRAPH_HOLDER_SQL}
                    AND memory_id IN (
                        SELECT memory_id FROM loom.entity_type_rows
                        WHERE org = {{org:String}} AND namespace = {{ns:String}}
                          AND entity IN {{entities:Array(String)}}
                          AND entity_type IN {{accepted:Array(String)}}))
            GROUP BY entity, entity_type
            """,
            params={
                "org": org,
                "ns": namespace,
                "entities": part,
                "accepted": sorted(set(accepted)),
            },
        )
        for r in rows:
            entity, entity_type, n = str(r["entity"]), str(r["entity_type"]), int(r["rows"])
            held = best.get(entity)
            if held is None or n > held[0] or (n == held[0] and entity_type < held[1]):
                best[entity] = (n, entity_type)
    return {entity: entity_type for entity, (_n, entity_type) in best.items()}

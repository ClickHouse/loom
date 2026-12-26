"""The physical inputs to a small, embedded repository's file previews.

The directory has one owner. The reader still races inserts, merges, background
mutations and embedding repairs that leave the Git revision unchanged. Compare the
whole part inventory at both ends of a fill and on every reuse. A different engine,
a table replacement or a changed part makes the old data unusable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.core.ch import decision_reads
from server.core.ch_names import database
from server.core.repo_base import _CHClient

# Include the inputs to the hourly snapshot and to its on-demand calculation.
_TABLES = (
    "code_chunks",
    "code_doc_stats",
    "code_term_df",
    "code_term_freq",
    "code_symbols",
    "code_symbol_stats",
    "code_unit_signal",
    "code_pr_history",
)
# not a setting: the parts one inventory read returns, which every fill and every reuse
# reads and compares; a repository with more is not prepared, and its own reads answer
_MAX_PARTS = 256
# not a setting: the uncompressed bytes of the parts a prepared repository may hold, which
# makes it a small one; a larger one is not prepared, and its own reads answer
_MAX_BYTES = 96 * 1024 * 1024
_NIL = "00000000-0000-0000-0000-000000000000"


@dataclass(frozen=True)
class Inventory:
    node: str
    parts: tuple[tuple[str, str, str, str], ...]
    populated: frozenset[str]


def _checked(rows: list[dict[str, Any]]) -> Inventory | None:
    if not rows or len(rows) > _MAX_PARTS:
        return None
    node = str(rows[0]["node"] or "")
    if node in ("", _NIL):
        return None
    names: set[str] = set()
    populated: set[str] = set()
    parts: list[tuple[str, str, str, str]] = []
    size = 0
    for row in rows:
        table, identity = str(row["source"]), str(row["id"] or "")
        if identity in ("", _NIL) or str(row["node"]) != node or row["pending"]:
            return None
        names.add(table)
        part = str(row["part"] or "")
        digest = str(row["digest"] or "")
        if part:
            if (
                len(digest) != 32
                or not digest.strip("0")
                or row["masked"]
                or part.startswith("patch-")
            ):
                return None
            populated.add(table)
            size += int(row["bytes"])
        parts.append((table, identity, part, digest))
    if names != set(_TABLES) or "code_chunks" not in populated or size > _MAX_BYTES:
        return None
    return Inventory(node, tuple(parts), frozenset(populated))


async def inventory(ch: _CHClient) -> Inventory | None:
    """Read metadata only. Empty tables participate, including an empty outcome log."""
    with decision_reads():
        rows = await ch.query_all(
            """
        SELECT serverUUID() AS node, t.name AS source, t.uuid AS id,
               p.name AS part, p.hash_of_all_files AS digest,
               p.has_lightweight_delete AS masked, p.data_uncompressed_bytes AS bytes,
               t.name IN (
                   SELECT table FROM system.mutations
                   WHERE database = {db:String} AND NOT is_done
               ) AS pending
        FROM system.tables AS t
        LEFT JOIN (
            SELECT table, name, hash_of_all_files, has_lightweight_delete, data_uncompressed_bytes
            FROM system.parts
            WHERE database = {db:String} AND table IN {names:Array(String)} AND active
        ) AS p ON p.table = t.name
        WHERE t.database = {db:String} AND t.name IN {names:Array(String)}
          AND endsWith(t.engine, 'MergeTree')
        ORDER BY source, part
        LIMIT {cap:UInt32}
        """,
            {"db": database(), "names": list(_TABLES), "cap": _MAX_PARTS + 1},
        )
    return _checked(rows)

"""The absorbs begun in this deployment that have not landed (`loom instance absorb`). An
absorb records the orgs it brings in `loom.move_partitions` before it copies a row of
them, and until its cutover lands (its `loom.deployment_moves` row as target reads
`moved`) each of its passes deletes those orgs' rows here as its own copies. A row of one
of those orgs that anything else writes here is deleted by its next pass, so an import
into one, and an org created under one's name, refuse
(docs/architecture/deployment-moves.md)."""

from __future__ import annotations

import json
from typing import Any

# The start of every absorb's record key: `absorb:<source deployment id>:<orgs>`.
ABSORB_PREFIX = "absorb:"
# The row of an absorb's record in `move_partitions` that lists, as JSON in `source_parts`,
# the orgs its passes copied rows of here: table '' names no table.
ORGS_RECORD = ("", "orgs")

# `ifNull`: with `join_use_nulls` on, a LEFT JOIN reads a missing row's columns as NULL.
_UNLANDED = (
    "SELECT p.move_id AS move_id, p.source_parts AS orgs, ifNull(m.source, '') AS source "
    "FROM (SELECT move_id, source_parts FROM loom.move_partitions FINAL "
    "WHERE startsWith(move_id, {prefix:String}) AND table_name = {t:String} "
    "AND partition_id = {i:String}) AS p "
    "LEFT JOIN (SELECT move_id, source, state FROM loom.deployment_moves FINAL "
    "WHERE role = 'target') AS m USING (move_id) "
    "WHERE ifNull(m.state, '') != 'moved'"
)


def deployment_of(key: str) -> str:
    """The source deployment's id in an absorb's record key."""
    return key.removeprefix(ABSORB_PREFIX).partition(":")[0]


async def unlanded(ch: Any, orgs: list[str]) -> dict[str, tuple[str, str]]:
    """Each of `orgs` an absorb begun here and not landed names, with the id of the
    deployment it comes from and that deployment's address as the absorb recorded it (no
    password)."""
    if not orgs:
        return {}
    from server.core.ch import decision_settings

    rows = await ch.query_all(
        _UNLANDED,
        params={"prefix": ABSORB_PREFIX, "t": ORGS_RECORD[0], "i": ORGS_RECORD[1]},
        settings=decision_settings(),
    )
    asked, out = set(orgs), dict[str, tuple[str, str]]()
    for r in rows:
        for org in json.loads(str(r["orgs"])):
            if org in asked:
                out.setdefault(str(org), (deployment_of(str(r["move_id"])), str(r["source"])))
    return out

"""loom.label_sets and loom.label_removals: the entries each label set of a shadow stands for,
and the removal entries a target's rows carry (docs/architecture/labels.md).

Both are written before the row that needs them, by waited inserts: acknowledged once the
table's replicas hold them, never buffered, so every replica's sequentially consistent read
sees them. The reads of the label set and the removal entries a write may store again run
as decision statements. `label_sets_pg` keeps both under the Postgres memory authority.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core import ch

SETS: Final = "loom.label_sets"
REMOVALS: Final = "loom.label_removals"
# A waited insert: a majority of the replicas hold it before the row that needs it is written.
_WRITE_SETTINGS: Final = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}
# One removal entry of a target: (removed namespace, its incarnation, the rule).
RemovalKey = tuple[str, int, str]
# not a setting: the entries one write's label may carry is far below it
_ENTRIES_MAX: Final = 1_000
_SET_LIVE_SQL: Final = f"""
SELECT 1
FROM {SETS} FINAL
WHERE org = {{org:String}} AND namespace = {{shadow:String}}
  AND label_set_id = {{label_set_id:UInt64}} AND removed = 0
LIMIT 1
"""
_ENTRIES_SQL: Final = f"""
SELECT removed_namespace, incarnation, rule, est_rows, cleared
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND (removed_namespace, incarnation, rule) IN {{keys:Array(Tuple(String, UInt64, String))}}
LIMIT {_ENTRIES_MAX}
"""


async def insert_set(
    org: str, shadow: str, label_set_id: int, entries: Sequence[str], *, actor: str
) -> None:
    """Store one label set of `shadow`: the entries `label_set_id` stands for, live."""
    row = {
        "org": org,
        "namespace": shadow,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "actor": actor,
        "removed": 0,
    }
    await ch.get_client().insert(SETS, [row], settings=dict(_WRITE_SETTINGS))


async def set_live(org: str, shadow: str, label_set_id: int) -> bool:
    """Whether `shadow` holds `label_set_id` live, read with sequential consistency."""
    with ch.query_tag("labels.set_live"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _SET_LIVE_SQL,
            {"org": org, "shadow": shadow, "label_set_id": label_set_id},
            settings=ch.decision_settings(),
        )
    return bool(rows)


async def removal_entries(
    org: str, target: str, keys: Sequence[RemovalKey]
) -> dict[RemovalKey, tuple[int, bool]]:
    """Each of `keys` the target's removal summary holds, with its planning estimate and
    whether a verifying count cleared it, read with sequential consistency."""
    if not keys:
        return {}
    with ch.query_tag("labels.removal_entries"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _ENTRIES_SQL,
            {"org": org, "target": target, "keys": [list(k) for k in keys]},
            settings=ch.decision_settings(),
        )
    return {
        (str(r["removed_namespace"]), int(r["incarnation"]), str(r["rule"])): (
            int(r["est_rows"] or 0),
            bool(r["cleared"]),
        )
        for r in rows
    }


async def insert_removals(
    org: str, target: str, entries: Sequence[tuple[RemovalKey, int]], *, actor: str
) -> None:
    """Store removal entries of `target`, each live with the estimate it already held."""
    rows: list[dict[str, Any]] = [
        {
            "org": org,
            "namespace": target,
            "removed_namespace": namespace,
            "incarnation": incarnation,
            "rule": rule,
            "est_rows": est_rows,
            "cleared": 0,
            "actor": actor,
        }
        for (namespace, incarnation, rule), est_rows in entries
    ]
    if rows:
        await ch.get_client().insert(REMOVALS, rows, settings=dict(_WRITE_SETTINGS))

"""loom.label_sets and loom.label_removals: the entries each label set of a shadow stands for,
and the removal entries a target's rows carry (docs/architecture/labels.md).

Both are written before the row that needs them, by waited inserts: acknowledged once the
table's replicas hold them, never buffered, so every replica's sequentially consistent read
sees them. The read of the removal entries a write may store again runs as a decision
statement. `label_sets_pg` keeps both under the Postgres memory authority.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Final, cast

from server.core import ch, ch_params
from server.core.datetimes import naive_utc_now
from server.core.label_scope import SUMMARY_COLUMNS, RemovalRule, SummaryEntry

SETS: Final = "loom.label_sets"
REMOVALS: Final = "loom.label_removals"
# Every column of a summary row a write sets; `version` is its insert time.
REMOVAL_COLUMNS: Final = ("org", *SUMMARY_COLUMNS)
# One removal entry of a target: (removed namespace, its incarnation, the rule).
RemovalKey = tuple[str, int, str]
# not a setting: the entries one write's label may carry is far below it
_ENTRIES_MAX: Final = 1_000
_ENTRIES_SQL: Final = f"""
SELECT removed_namespace, incarnation, rule, est_rows, cleared
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND (removed_namespace, incarnation, rule) IN {{keys:Array(Tuple(String, UInt64, String))}}
LIMIT {_ENTRIES_MAX}
"""
# The live label sets of any shadow that carry one of the item sets asked: few per org,
# read in the org's range.
_CARRYING_SQL: Final = f"""
SELECT namespace, label_set_id, item_set_id
FROM {SETS} FINAL
WHERE org = {{org:String}} AND item_set_id IN {{ids:Array(UInt64)}} AND removed = 0
"""


async def insert_set(
    org: str,
    shadow: str,
    label_set_id: int,
    entries: Sequence[str],
    *,
    actor: str,
    item_set_id: int = 0,
    item_count: int = 0,
) -> None:
    """Store one label set of `shadow`: the entries `label_set_id` stands for and the item
    set it carries with its size (0 for none, `label_item_sets`), live."""
    row = {
        "org": org,
        "namespace": shadow,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "actor": actor,
        "removed": 0,
        "item_set_id": item_set_id,
        "item_count": item_count,
    }
    await ch.get_client().insert(SETS, [row], settings=ch.waited_insert_settings())


async def carrying(org: str, item_set_ids: Iterable[int]) -> list[tuple[str, int, int]]:
    """(shadow, label set id, item set id) of each live label set that carries one of
    `item_set_ids`, sorted, read with sequential consistency, one statement per part of the
    ids that fits a form field."""
    out: list[tuple[str, int, int]] = []
    with ch.query_tag("labels.sets_carrying"), ch.sequential_reads():
        for part in ch_params.chunks(sorted({i for i in item_set_ids if i})):
            rows = await ch.get_client().query_all(
                _CARRYING_SQL, {"org": org, "ids": part}, settings=ch.decision_settings()
            )
            out += [
                (str(r["namespace"]), int(r["label_set_id"]), int(r["item_set_id"])) for r in rows
            ]
    return sorted(out)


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


def removal_row(org: str, entry: SummaryEntry) -> dict[str, Any]:
    """The summary row of `entry`, every column of `REMOVAL_COLUMNS`: the one row every
    writer of the summary builds, a labelled write's and the recount's."""
    return {
        "org": org,
        "namespace": entry.target,
        "removed_namespace": entry.namespace,
        "incarnation": entry.incarnation,
        "rule": entry.rule,
        "est_rows": entry.est_rows,
        "counted_at": entry.counted_at,
        "cleared": int(entry.cleared),
        "actor": entry.actor,
    }


async def insert_removals(
    org: str, target: str, entries: Sequence[tuple[RemovalKey, int]], *, actor: str
) -> None:
    """Store removal entries of `target`, each live with the estimate it already held and
    due a count (`label_removals`), every column set."""
    now = naive_utc_now()
    rows = [
        removal_row(
            org,
            SummaryEntry(
                target,
                namespace,
                incarnation,
                cast("RemovalRule", rule),
                est_rows,
                counted_at=now,
                actor=actor,
            ),
        )
        for (namespace, incarnation, rule), est_rows in entries
    ]
    if rows:
        await ch.get_client().insert(REMOVALS, rows, settings=ch.waited_insert_settings())

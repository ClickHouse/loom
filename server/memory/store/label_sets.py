"""loom.label_sets and loom.label_removals: the entries each label set of a shadow stands for,
and the removal entries a target's rows carry (docs/architecture/labels.md).

Both are written before the row that needs them, by waited inserts: acknowledged once the
table's replicas hold them, never buffered, so every replica's sequentially consistent read
sees them. The reads of the label set and the removal entries a write may store again run
as decision statements. `label_sets_pg` keeps both under the Postgres memory authority.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple, cast

from server.core import ch
from server.core.datetimes import naive_utc_now_ms
from server.core.label_scope import SUMMARY_COLUMNS, RemovalRule, SummaryEntry

SETS: Final = "loom.label_sets"
REMOVALS: Final = "loom.label_removals"
# Every column of a summary row a write sets; `version` is its insert time.
REMOVAL_COLUMNS: Final = ("org", *SUMMARY_COLUMNS)
# A waited insert: a majority of the replicas hold it before the row that needs it is written.
_WRITE_SETTINGS: Final = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}
# One removal entry of a target: (removed namespace, its incarnation, the rule).
RemovalKey = tuple[str, int, str]
# not a setting: the entries one write's label may carry is far below it
_ENTRIES_MAX: Final = 1_000
_SET_SQL: Final = f"""
SELECT removed, first_at, actor
FROM {SETS} FINAL
WHERE org = {{org:String}} AND namespace = {{shadow:String}}
  AND label_set_id = {{label_set_id:UInt64}}
LIMIT 1
"""
_ENTRIES_SQL: Final = f"""
SELECT removed_namespace, incarnation, rule, est_rows, counted_at, cleared, actor
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND (removed_namespace, incarnation, rule) IN {{keys:Array(Tuple(String, UInt64, String))}}
LIMIT {_ENTRIES_MAX}
"""


class HeldRemoval(NamedTuple):
    """A removal entry the summary holds: its planning estimate, when that was counted,
    whether a verifying count cleared it, and who stored it."""

    est_rows: int
    counted_at: datetime
    cleared: bool
    actor: str


async def stored_set(org: str, shadow: str, label_set_id: int) -> Mapping[str, Any] | None:
    """The row of `label_set_id` `shadow` holds, live or removed (`removed`, `first_at`,
    `actor`), read with sequential consistency; None when it holds none."""
    with ch.query_tag("labels.stored_set"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _SET_SQL,
            {"org": org, "shadow": shadow, "label_set_id": label_set_id},
            settings=ch.decision_settings(),
        )
    return rows[0] if rows else None


async def insert_set(
    org: str,
    shadow: str,
    label_set_id: int,
    entries: Sequence[str],
    *,
    actor: str,
    held: Mapping[str, Any] | None,
) -> None:
    """Store one label set of `shadow`, live, with every column but the table's version. A
    set made live again keeps the `first_at` and `actor` of the row it replaces (`held`),
    as the Postgres authority keeps them. Two writers that store a new set at once each
    stamp their own, and the newer row stays: the set is the same."""
    row = {
        "org": org,
        "namespace": shadow,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "first_at": held["first_at"] if held else naive_utc_now_ms(),
        "actor": held["actor"] if held else actor,
        "removed": 0,
    }
    await ch.get_client().insert(SETS, [row], settings=dict(_WRITE_SETTINGS))


async def removal_entries(
    org: str, target: str, keys: Sequence[RemovalKey]
) -> dict[RemovalKey, HeldRemoval]:
    """Each of `keys` the target's removal summary holds, live or cleared, read with
    sequential consistency."""
    if not keys:
        return {}
    with ch.query_tag("labels.removal_entries"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _ENTRIES_SQL,
            # A `Tuple` parameter parses only from `(...)`; a list binds as `[...]`, which
            # ClickHouse refuses.
            {"org": org, "target": target, "keys": [tuple(k) for k in keys]},
            settings=ch.decision_settings(),
        )
    return {
        (str(r["removed_namespace"]), int(r["incarnation"]), str(r["rule"])): HeldRemoval(
            int(r["est_rows"] or 0), r["counted_at"], bool(r["cleared"]), str(r["actor"])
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
    org: str, target: str, entries: Sequence[tuple[RemovalKey, HeldRemoval | None]], *, actor: str
) -> None:
    """Store removal entries of `target`, live, with every column but the table's version.
    An entry made live again keeps the estimate, count time and actor of the row it
    replaces, as the Postgres authority keeps them; a new one has no estimate yet."""
    now = naive_utc_now_ms()
    rows = [
        removal_row(
            org,
            SummaryEntry(
                target,
                namespace,
                incarnation,
                cast("RemovalRule", rule),
                held.est_rows if held else 0,
                counted_at=held.counted_at if held else now,
                actor=held.actor if held else actor,
            ),
        )
        for (namespace, incarnation, rule), held in entries
    ]
    if rows:
        await ch.get_client().insert(REMOVALS, rows, settings=dict(_WRITE_SETTINGS))

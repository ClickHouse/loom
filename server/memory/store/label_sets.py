"""loom.label_sets and loom.label_removals: the entries each label set of a shadow stands for,
and the removal entries a target's rows carry (docs/architecture/labels.md).

Both are written before the row that needs them, by waited inserts: acknowledged once the
table's replicas hold them, never buffered, so every replica's sequentially consistent read
sees them. The reads of the label set and the removal entries a write may store again run
as decision statements. `label_sets_pg` keeps both under the Postgres memory authority.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple, cast

from server.core import ch, ch_params, label_scope
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.datetimes import naive_utc_now_ms
from server.core.label_scope import SUMMARY_COLUMNS, RemovalRule, SummaryEntry

SETS: Final = "loom.label_sets"
REMOVALS: Final = "loom.label_removals"
# Every column of a summary row a write sets; `version` is its insert time.
REMOVAL_COLUMNS: Final = ("org", *SUMMARY_COLUMNS)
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
# The item set each live label set asked by (shadow, id) carries: a primary-key read, one
# row per key at most.
_ITEMS_CARRIED_SQL: Final = f"""
SELECT namespace, label_set_id, item_set_id, item_count
FROM {SETS} FINAL
WHERE org = {{org:String}}
  AND (namespace, label_set_id) IN {{keys:Array(Tuple(String, UInt64))}}
  AND removed = 0
LIMIT {{limit:UInt32}}
"""
# The live label sets of any shadow that carry one of the item sets asked: few per org,
# read in the org's range.
_CARRYING_SQL: Final = f"""
SELECT namespace, label_set_id, item_set_id
FROM {SETS} FINAL
WHERE org = {{org:String}} AND item_set_id IN {{ids:Array(UInt64)}} AND removed = 0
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
    item_set_id: int = 0,
    item_count: int = 0,
) -> None:
    """Store one label set of `shadow`, live, with every column but the table's version:
    the entries `label_set_id` stands for and the item set it carries with its size (0 for
    none, `label_item_sets`). A set made live again keeps the `first_at` and `actor` of the
    row it replaces (`held`), as the Postgres authority keeps them. Two writers that store a
    new set at once each stamp their own, and the newer row stays: the set is the same.
    Raises ValueError for a set that carries items under another id than its label's
    (`label_scope.refuse_misnamed_set`)."""
    label_scope.refuse_misnamed_set(label_set_id, entries, item_set_id)
    row = {
        "org": org,
        "namespace": shadow,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "first_at": held["first_at"] if held else naive_utc_now_ms(),
        "actor": held["actor"] if held else actor,
        "removed": 0,
        "item_set_id": item_set_id,
        "item_count": item_count,
    }
    await ch.get_client().insert(SETS, [row], settings=sequential_quorum_insert_settings())


async def items_carried(
    org: str, keys: Iterable[tuple[str, int]]
) -> dict[tuple[str, int], tuple[int, int]]:
    """For each live label set of `keys` (shadow, label set id), the item set it carries
    (0 for none) and that set's size, read with sequential consistency, one statement per
    part of the keys that fits a form field. A key no live set holds answers none."""
    out: dict[tuple[str, int], tuple[int, int]] = {}
    with ch.query_tag("labels.items_carried"), ch.sequential_reads():
        for part in ch_params.chunks(sorted(set(keys))):
            params = {"org": org, "keys": part, "limit": len(part)}
            rows = await ch.get_client().query_all(
                _ITEMS_CARRIED_SQL, params, settings=ch.decision_settings()
            )
            for r in rows:
                key = (str(r["namespace"]), int(r["label_set_id"]))
                out[key] = (int(r["item_set_id"]), int(r["item_count"]))
    return out


async def carrying(org: str, item_set_ids: Iterable[int]) -> list[tuple[str, int, int]]:
    """(shadow, label set id, item set id) of each live label set that carries one of
    `item_set_ids`, read with sequential consistency, one statement per part of the ids
    that fits a form field."""
    out: list[tuple[str, int, int]] = []
    with ch.query_tag("labels.sets_carrying"), ch.sequential_reads():
        for part in ch_params.chunks(sorted({i for i in item_set_ids if i})):
            rows = await ch.get_client().query_all(
                _CARRYING_SQL, {"org": org, "ids": part}, settings=ch.decision_settings()
            )
            out += [
                (str(r["namespace"]), int(r["label_set_id"]), int(r["item_set_id"])) for r in rows
            ]
    return out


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
        await ch.get_client().insert(REMOVALS, rows, settings=sequential_quorum_insert_settings())


# Every table whose rows carry removal entries: the heads, their versions, the rows beside
# them, the derived rows, the drafts, whose publish stores theirs on a document, the
# asked changes and the copy of each document's label columns (its label head). `loom
# reconcile` reads them all, and the label upkeep's count all but those it names
# (`label_removals.counted_tables`), so an entry an open draft carries stays live.
CARRYING_TABLES: Final = frozenset(
    {
        *label_scope.LABELLED_TABLES,
        *label_scope.LABELLED_HISTORY,
        *label_scope.DEPENDENT_TABLES,
        *label_scope.CARRYING_DERIVED,
        "loom.document_drafts",
        # A reader is shown an asked change only when its scope admits every ask's label.
        "loom.memory_change_requests",
        # The held rows' label term judges a held row by this copy.
        "loom.document_label_heads",
        # Held values go with their document at erasure. Each keeps the removals of
        # the version whose screening decision it records, even after a later write.
        "loom.knowledge_held_items",
    }
)
# The removal entries a decision purge recorded of a purged decision's head, under the
# name that held it (`decision_sources.purged_label`), by which the cascade counts admit
# the decision.
_PURGED_LABELS: Final = (
    "SELECT org, purged_label.namespace AS label_namespace, "
    "arrayJoin(purged_label.reach_removed) AS entry FROM loom.decision_sources "
    "WHERE notEmpty(purged_label.reach_removed)"
)


async def carried_removals() -> list[tuple[str, str, str]]:
    """Each distinct (org, namespace, removal entry) a stored row of any version carries,
    in every carrying table, or a purged decision's recorded label (`_PURGED_LABELS`):
    what the summary must hold for the rows to be read as they were written. An
    operator's read of the whole store (`loom reconcile`), and a decision statement: an
    entry it misses leaves a row it carries readable by every reader its removal leaves
    out."""
    rows = " UNION DISTINCT ".join(
        [
            *(
                f"SELECT org, namespace, arrayJoin(reach_removed) AS entry FROM {t} "
                "WHERE notEmpty(reach_removed)"
                for t in sorted(CARRYING_TABLES)
            ),
            _PURGED_LABELS,
        ]
    )
    with ch.query_tag("labels.carried_removals"), ch.sequential_reads():
        found: Iterable[dict[str, Any]] = await ch.get_client().query_all(
            f"SELECT DISTINCT org, namespace, entry FROM ({rows}) ORDER BY org, namespace, entry",
            {},
            settings=ch.decision_settings(),
        )
    return [(str(r["org"]), str(r["namespace"]), str(r["entry"])) for r in found]


# The label sets that name one of `names` at an incarnation below `before`, in any shadow
# but those of `names`: an entry is `<namespace>#<incarnation>`, a person's has no '#'.
_SETS_NAMING: Final = f"""
SELECT namespace, label_set_id
FROM {SETS} FINAL
WHERE org = {{org:String}} AND namespace NOT IN {{shadows:Array(String)}}
  AND arrayExists(
    e -> splitByChar('#', e)[1] IN {{names:Array(String)}}
      AND toUInt64OrZero(splitByChar('#', e)[2]) < {{before:UInt64}},
    input_namespaces)
ORDER BY namespace, label_set_id
"""
# The removal entries that name one of `names` at an incarnation below `before`, in any
# target but `names`.
_ENTRIES_NAMING: Final = f"""
SELECT namespace, removed_namespace, incarnation, rule
FROM {REMOVALS} FINAL
WHERE org = {{org:String}} AND removed_namespace IN {{names:Array(String)}}
  AND incarnation < {{before:UInt64}} AND namespace NOT IN {{names:Array(String)}}
ORDER BY namespace, removed_namespace, incarnation, rule
"""


async def sets_naming(
    org: str, names: Sequence[str], shadows: Sequence[str], before: int
) -> list[tuple[str, int]]:
    """(shadow, label_set_id) of each label set, removed or live, with an entry naming one
    of `names` at an incarnation below `before`, outside `shadows`; read with sequential
    consistency."""
    with ch.query_tag("labels.sets_naming"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _SETS_NAMING,
            {"org": org, "names": list(names), "shadows": list(shadows), "before": before},
        )
    return [(str(r["namespace"]), int(r["label_set_id"])) for r in rows]


async def entries_naming(org: str, names: Sequence[str], before: int) -> list[tuple[str, str]]:
    """(target, '<ns>#<inc>:<rule>') of each removal entry, cleared or live, naming one of
    `names` at an incarnation below `before`, in any other target; read with sequential
    consistency."""
    with ch.query_tag("labels.entries_naming"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _ENTRIES_NAMING, {"org": org, "names": list(names), "before": before}
        )
    return [
        (str(r["namespace"]), f"{r['removed_namespace']}#{int(r['incarnation'])}:{r['rule']}")
        for r in rows
    ]

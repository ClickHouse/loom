"""The folded reinforcement signal lives beside the vector table, not on it.

`loom.memory_reinforcement` holds the usage fold's absolute targets per
(org, namespace, agent, user_id, memory_key). The fold inserts a versioned row
(ReplacingMergeTree) instead of lightweight-UPDATEing `loom.memory_embeddings`,
so the vector table carries no patch parts and its codes-first read keeps its
lazy step. The fact leg reads this table after its fetch for
the candidates it returned and recomputes the decayed boost here, in Python,
with the same formula the SQL rank expression uses for the write-time base.
A pinned row takes no boost and a locked or verified one does not decay
(`reads.Hold`). The table keeps a row for each memory it folds, keyed by the namespace the
memory is stored in, its agent, user and key, and its id, so a fold of one memory never
replaces another's: a key the writer holds in two sessions is two memories with a row
each. A row of the namespace takes the row of the memory it holds, which the hold read
names, and a row of the derived shadow takes none (`_own_fold`).

Everything that touches the table is in this module: the column set (the
RMT rule — every column on every row), the insert funnel, the keyed lookup
statement, and the boost arithmetic.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from server.core.datetimes import naive_utc_now
from server.core.datetimes import to_naive_utc as _naive
from server.core.naming import is_shadow
from server.core.repo_base import query_all_sliced
from server.memory.store.reads import Hold, HoldKey, hold_key
from server.memory.store.rows import next_version, uuid_or_none

log = logging.getLogger(__name__)

TABLE = "loom.memory_reinforcement"

# Canonical column list — mirrors the table's DDL. A row inserted
# without one of these lands the schema DEFAULT, which FINAL then surfaces
# over the prior real value; the builder below fills every column.
REINFORCEMENT_PERSISTED_COLS: dict[str, Any] = {
    "org": "",
    "namespace": "",
    "agent": "-",
    "user_id": "-",
    "memory_key": "",
    "reinforcement_count": 1,
    "last_reinforced_at": None,
    # The memory the row was folded for (`usage_counters.folded_join`) and its usage totals,
    # which the build before this one orders the stack and the score list by.
    "memory_id": "00000000-0000-0000-0000-000000000000",
    "evidence_total": 0,
    "recall_total": 0,
    "last_recalled_at": datetime(1970, 1, 1),  # never recalled
    "version": 0,
}


def build_reinforcement_row(**overrides: Any) -> dict[str, Any]:
    """A complete `loom.memory_reinforcement` row. Unknown column names raise:
    a typo'd override is a bug, not a silently dropped value."""
    unknown = [k for k in overrides if k not in REINFORCEMENT_PERSISTED_COLS]
    if unknown:
        raise ValueError(f"build_reinforcement_row: unknown columns {unknown}")
    row: dict[str, Any] = dict(REINFORCEMENT_PERSISTED_COLS)
    row.update(overrides)
    if row.get("last_reinforced_at") is None:
        row["last_reinforced_at"] = naive_utc_now()
    if not row.get("version"):
        row["version"] = next_version()
    return row


async def insert_reinforcement_rows(rows: list[dict[str, Any]], *, ch: Any) -> None:
    """The one funnel for the table's inserts: committed (not async) so a fold
    that returns has landed, the same setting the vector table's inserts use."""
    if not rows:
        return
    await ch.insert(TABLE, rows, settings={"async_insert": 0, "wait_for_async_insert": 1})


# (agent, user_id, memory_key, memory_id): what the fold writes one row per, in a namespace.
FoldKey = tuple[str, str, str, str]


class Folded(NamedTuple):
    """The newest folded row of a `FoldKey`."""

    score: int  # `usage_score.helped`
    last: datetime  # when its newest credit was recorded
    memory_id: str  # the memory it was folded for: a key held in two sessions is two


def reinforcement_lookup_sql() -> str:
    """The keyed post-fetch read: the newest folded values of each memory under the
    candidates' keys in one (org, namespace). (org, namespace) lead the sorting key and
    memory_key follows the writer in it, so the read covers the namespace's range of the
    table; argMax by version is the RMT collapse without FINAL, grouped by the table's key,
    so the statement answers a row for each folded memory of the candidates' keys."""
    return f"""
        SELECT agent, user_id, memory_key, toString(memory_id) AS mid,
               argMax(reinforcement_count, version) AS reinforcement_count,
               argMax(last_reinforced_at, version) AS last_reinforced_at
        FROM {TABLE}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key IN {{keys:Array(String)}}
        GROUP BY agent, user_id, memory_key, memory_id
    """


async def fetch_reinforcement(
    ch: Any, *, org: str, namespace: str, memory_keys: list[str]
) -> dict[FoldKey, Folded]:
    """The newest folded row of each memory whose identity holds one of `memory_keys`.
    `ch` is any client with `query_all(sql, params)` (the repo protocols differ only in
    parameter spelling, so this is structural by hand)."""
    keys = sorted({str(k) for k in memory_keys if k})
    rows = await query_all_sliced(
        ch, reinforcement_lookup_sql(), {"org": org, "ns": namespace, "keys": keys}, "keys"
    )
    out: dict[FoldKey, Folded] = {}
    for r in rows:
        last = r.get("last_reinforced_at")
        if not isinstance(last, datetime):
            continue
        mid = str(r.get("mid") or "")
        ident = (
            str(r.get("agent") or ""),
            str(r.get("user_id") or ""),
            str(r.get("memory_key") or ""),
            mid,
        )
        out[ident] = Folded(int(r.get("reinforcement_count") or 1), last, mid)
    return out


def _raw_reinforcement(
    count: int,
    last_reinforced_at: datetime | None,
    created_at: datetime | None,
    *,
    half_life_days: float,
    use_scale: float = 0.0,
    held: bool = False,
    now: datetime | None = None,
) -> float:
    """ln(1+n) · decay with no weight and no cap — the quantity the fold
    scales by the pool's maximum. A held row does not decay."""
    n = max(float(count) - 1.0, 0.0)
    if held:
        return math.log1p(n)
    anchor = last_reinforced_at or created_at
    if anchor is None or n <= 0.0:
        return 0.0
    ref = _naive(now) if now is not None else naive_utc_now()
    days = float((ref.date() - _naive(anchor).date()).days)
    half_life = float(half_life_days) * (1.0 + float(use_scale) * math.log1p(n))
    return math.log1p(n) * math.exp(-days / max(half_life, 1.0))


_NO_HOLD = Hold(pinned=False, held=False)


class _Plan(NamedTuple):
    row: dict[str, Any]
    n: int
    last: datetime | None
    created: datetime | None
    hold: Hold


def takes_fold(namespace: str, fold: Folded, memory_ids: Collection[str]) -> bool:
    """Whether a row stored in `namespace` that holds one of `memory_ids` takes `fold`, a
    folded row of its identity.

    The fold keeps a row for each memory it folds, with no session and no label column. A
    row of the derived shadow takes none and ranks by its write-time base, the same whether
    or not a copy its reader is not served was folded. The fold's rows read for the
    namespace are its own, which a kept version in the shadow, keeping the shared row's id,
    never takes either.

    A row of the namespace itself takes the folded row written for a memory it holds, so a
    copy in another session never lends it its count, and a row with no hold takes none.
    A folded row that names no memory, as a build before the fold stamped the id wrote it,
    is taken by no row: it may be any copy's, a hidden one's too. `usage_counters.folded_join`
    joins it to none either."""
    if is_shadow(namespace) or not uuid_or_none(fold.memory_id):
        return False
    return fold.memory_id in memory_ids


def _own_fold(folded: Mapping[FoldKey, Folded], ident: HoldKey, hold: Hold) -> Folded | None:
    """The folded row of the memory the row's hold names, when the row takes it
    (`takes_fold`), else None."""
    namespace, agent, user, _session, key = ident
    hit = folded.get((agent, user, key, hold.memory_id))
    return hit if hit is not None and takes_fold(namespace, hit, (hold.memory_id,)) else None


def _plan_rows(
    rows: list[dict[str, Any]],
    folded: Mapping[FoldKey, Folded],
    holds: Mapping[HoldKey, Hold],
) -> list[_Plan]:
    """Every row's count, clock and hold: a row with no folded entry of its own memory
    keeps its write-time base (the pool's zero when it has none), which a restatement
    raises, so its hold counts too."""
    plan: list[_Plan] = []
    for r in rows:
        ident = hold_key(r)
        hold = holds.get(ident, _NO_HOLD)
        hit = _own_fold(folded, ident, hold)
        base_count = int(r.get("reinforcement_base") or 1)
        base_last = r.get("last_reinforced_base")
        last: datetime | None = base_last if isinstance(base_last, datetime) else None
        count = base_count
        if hit is not None:
            count = max(hit.score, base_count)
            last = hit.last
            if isinstance(base_last, datetime) and _naive(base_last) > _naive(last):
                last = base_last
        created = _parse_created(r.get("created_at"))
        plan.append(_Plan(r, count, last, created, hold))
    return plan


def _pool_boosts(raws: list[float], *, weight: float) -> list[float]:
    """weight · raw / max over the pool, centred on the mean share, so the
    pool's net lift is zero and only the order among its rows moves; a
    uniform or one-row pool gets nothing."""
    top = max(raws, default=0.0)
    shares = [(raw / top) if top > 0.0 else 0.0 for raw in raws]
    if not shares:
        return []
    mean_share = sum(shares) / len(shares)
    return [float(weight) * (share - mean_share) for share in shares]


def apply_folded_reinforcement(
    rows: list[dict[str, Any]],
    folded: Mapping[FoldKey, Folded],
    *,
    weight: float,
    half_life_days: float,
    use_scale: float = 0.0,
    holds: Mapping[HoldKey, Hold],
    eligible: Collection[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Re-score `rows` with the folded counts, pool-centred: each row's share
    is (ln(1+n)·decay) / max over the candidate rows, centred on the pool's
    mean share and scaled by `weight`. The term ranks within the pool
    whatever the counts' absolute scale (the SQL term saturates at its cap
    past a count of ~29), never exceeds `weight`, and lifts the pool by zero
    net. The SQL's own boost is replaced. `holds` names the pinned rows, which
    get no boost, and the held ones, which do not decay, and the memory each row holds,
    which decides the folded row it takes (`_own_fold`): a row of the derived shadow takes
    none and keeps its write-time base. A row whose `source_class` is not in `eligible`
    counts as unused (None: every class may earn a boost). Returns the number of rows
    re-scored."""
    if weight <= 0.0:
        return 0
    plan = _plan_rows(rows, folded, holds)
    # The pool is centred on its mean: in it, a pinned row at a share of 0 would be pushed
    # down and move the others.
    pool = [p for p in plan if not p.hold.pinned]
    raws = [
        _raw_reinforcement(
            p.n,
            p.last,
            p.created,
            half_life_days=half_life_days,
            use_scale=use_scale,
            held=p.hold.held,
            now=now,
        )
        if eligible is None or p.row.get("source_class") in eligible
        else 0.0
        for p in pool
    ]
    boosted = [(p.row, 0.0) for p in plan if p.hold.pinned]
    boosted += zip((p.row for p in pool), _pool_boosts(raws, weight=weight), strict=True)
    changed = 0
    for r, new_boost in boosted:
        old_boost = float(r.get("reinforcement_sql") or 0.0)
        if abs(new_boost - old_boost) < 1e-12:
            continue
        r["rank_score"] = float(r.get("rank_score") or 0.0) - old_boost + new_boost
        r["reinforcement_sql"] = new_boost
        changed += 1
    return changed


def _parse_created(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


__all__ = [
    "REINFORCEMENT_PERSISTED_COLS",
    "TABLE",
    "FoldKey",
    "Folded",
    "apply_folded_reinforcement",
    "build_reinforcement_row",
    "fetch_reinforcement",
    "insert_reinforcement_rows",
    "reinforcement_lookup_sql",
    "takes_fold",
]

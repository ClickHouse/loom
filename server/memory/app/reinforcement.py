"""The folded reinforcement signal lives beside the vector table, not on it.

`loom.memory_reinforcement` holds the usage fold's absolute targets per
(org, namespace, agent, user_id, memory_key), the namespace the memory is stored in (a
labelled memory's derived shadow), and every read keys a row by the namespace it is
stored in, so a shadow row never takes its target's count. The fold inserts a versioned row
(ReplacingMergeTree) instead of lightweight-UPDATEing `loom.memory_embeddings`,
so the vector table carries no patch parts and its codes-first read keeps its
lazy step. The fact leg reads this table after its fetch for
the candidates it returned and recomputes the decayed boost here, in Python,
with the same formula the SQL rank expression uses for the write-time base.
A pinned row takes no boost and a locked or verified one does not decay
(`reads.Hold`).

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
from server.core.repo_base import query_all_sliced
from server.memory.store.reads import Hold, HoldKey, hold_key
from server.memory.store.rows import next_version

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


# (namespace, agent, user_id, memory_key): what the fold writes one row per, by the
# namespace the memory is stored in.
FoldKey = tuple[str, str, str, str]


class Folded(NamedTuple):
    """The newest folded row of a `FoldKey`."""

    score: int  # `usage_score.helped`
    last: datetime  # when its newest credit was recorded
    memory_id: str  # the memory it was folded for: a key held in two sessions is two


def reinforcement_lookup_sql() -> str:
    """The keyed post-fetch read: the newest folded values for the candidates'
    keys in the namespaces their rows are stored in, of one org. A primary-key read (org,
    namespace lead the sorting key, memory_key is in it); argMax by version is the RMT
    collapse without FINAL, so the statement is one GROUP BY over a few dozen rows."""
    return f"""
        SELECT namespace, agent, user_id, memory_key,
               argMax(reinforcement_count, version) AS reinforcement_count,
               argMax(last_reinforced_at, version) AS last_reinforced_at,
               toString(argMax(memory_id, version)) AS mid
        FROM {TABLE}
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND memory_key IN {{keys:Array(String)}}
        GROUP BY namespace, agent, user_id, memory_key
    """


async def fetch_reinforcement(
    ch: Any, *, org: str, namespaces: Collection[str], memory_keys: Collection[str]
) -> dict[FoldKey, Folded]:
    """The newest folded row of each identity that holds one of `memory_keys` in one of
    `namespaces`, the names the rows asked about are stored in (a labelled row's derived
    shadow, which the request's label scope admitted), keyed by the namespace too. `ch` is
    any client with `query_all(sql, params)` (the repo protocols differ only in parameter
    spelling, so this is structural by hand). No name or no key reads nothing."""
    keys = sorted({str(k) for k in memory_keys if k})
    nss = sorted({str(n) for n in namespaces if n})
    if not keys or not nss:
        return {}
    rows = await query_all_sliced(
        ch, reinforcement_lookup_sql(), {"org": org, "nss": nss, "keys": keys}, "keys"
    )
    out: dict[FoldKey, Folded] = {}
    for r in rows:
        last = r.get("last_reinforced_at")
        if not isinstance(last, datetime):
            continue
        ident = (
            str(r.get("namespace") or ""),
            str(r.get("agent") or ""),
            str(r.get("user_id") or ""),
            str(r.get("memory_key") or ""),
        )
        out[ident] = Folded(int(r.get("reinforcement_count") or 1), last, str(r.get("mid") or ""))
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


# Row planes the fold knows. A row without `plane` is a fact
# row from the dense leg; a chunk pseudo-row carries `plane="chunk"` and the
# `parent_memory_key` its reinforcement is joined through.
PLANE_FACT = "fact"
PLANE_CHUNK = "chunk"

_NO_HOLD = Hold(pinned=False, held=False)


class _Plan(NamedTuple):
    row: dict[str, Any]
    n: int
    last: datetime | None
    created: datetime | None
    hold: Hold


def _row_plane(r: dict[str, Any]) -> str:
    return str(r.get("plane") or PLANE_FACT)


def _folded_by_key(folded: Mapping[FoldKey, Folded]) -> dict[tuple[str, str], Folded]:
    """The fold keyed by (namespace, memory_key) alone — the newest, largest count over
    the (agent, user_id) rows of a key in the namespace it is stored in. A chunk row
    joins its parent's reinforcement through this: the chunk table has
    no user_id column, so the identity lookup cannot apply."""
    out: dict[tuple[str, str], Folded] = {}
    for (namespace, _agent, _user, key), hit in folded.items():
        cur = out.get((namespace, key))
        if cur is None or (hit.score, _naive(hit.last)) > (cur.score, _naive(cur.last)):
            out[(namespace, key)] = hit
    return out


def stored_in(row: Mapping[str, Any]) -> str:
    """The namespace `row` is stored in, which keys its fold: '' for a row that names none,
    which takes no fold and is read under no name (`fetch_reinforcement`)."""
    return str(row.get("namespace") or "")


def _plan_rows(
    rows: list[dict[str, Any]],
    folded: Mapping[FoldKey, Folded],
    holds: Mapping[HoldKey, Hold],
) -> list[_Plan]:
    """Every row's count, clock and hold: a row with no folded entry keeps its
    write-time base (the pool's zero when it has none), which a restatement
    raises, so its hold counts too."""
    by_key = _folded_by_key(folded) if any(_row_plane(r) == PLANE_CHUNK for r in rows) else {}
    plan: list[_Plan] = []
    for r in rows:
        # The fold's keys have no session.
        _namespace, agent, user, _session, key = ident = hold_key(r)
        if _row_plane(r) == PLANE_CHUNK:
            hit = by_key.get((stored_in(r), str(r.get("parent_memory_key") or "")))
        else:
            hit = folded.get((stored_in(r), agent, user, key))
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
        plan.append(_Plan(r, count, last, created, holds.get(ident, _NO_HOLD)))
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
    holds: Mapping[HoldKey, Hold] | None = None,
    eligible: Collection[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Re-score `rows` with the folded counts, pool-centred: each row's share
    is (ln(1+n)·decay) / max over the candidate rows, centred on the pool's
    mean share and scaled by `weight`. The term ranks within the pool
    whatever the counts' absolute scale (the SQL term saturates at its cap
    past a count of ~29), never exceeds `weight`, and lifts the pool by zero
    net. The SQL's own boost is replaced. Each row takes the fold of its identity in the
    namespace it is stored in (its `namespace`), and rows carrying `plane="chunk"` join
    through `parent_memory_key` there. `holds` names the pinned rows, which
    get no boost, and the held ones, which do not decay. A row whose
    `source_class` is not in `eligible` counts as unused (None: every class may earn a
    boost). Returns the number of rows re-scored."""
    if weight <= 0.0:
        return 0
    plan = _plan_rows(rows, folded, holds or {})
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
    "PLANE_CHUNK",
    "PLANE_FACT",
    "REINFORCEMENT_PERSISTED_COLS",
    "TABLE",
    "FoldKey",
    "Folded",
    "apply_folded_reinforcement",
    "build_reinforcement_row",
    "fetch_reinforcement",
    "insert_reinforcement_rows",
    "reinforcement_lookup_sql",
    "stored_in",
]

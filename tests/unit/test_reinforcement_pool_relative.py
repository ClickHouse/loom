"""The reinforcement term ranks within the pool instead of saturating at the
SQL term's absolute cap."""

from __future__ import annotations

from datetime import datetime, timedelta

from server.memory.app.reinforcement import Folded, apply_folded_reinforcement
from server.memory.store.reads import Hold, hold_key


def _rows():
    now = datetime(2026, 9, 15, 7)
    return [
        {
            "agent": "a",
            "user_id": "-",
            "memory_key": "generic",
            "reinforcement_base": 1000,
            "last_reinforced_base": now,
            "created_at": now,
            "rank_score": 0.60,
            "reinforcement_sql": 0.5,
        },
        {
            "agent": "a",
            "user_id": "-",
            "memory_key": "specific",
            "reinforcement_base": 30,
            "last_reinforced_base": now,
            "created_at": now,
            "rank_score": 0.65,
            "reinforcement_sql": 0.5,
        },
        {
            "agent": "a",
            "user_id": "-",
            "memory_key": "fresh",
            "reinforcement_base": 1,
            "last_reinforced_base": now,
            "created_at": now,
            "rank_score": 0.70,
            "reinforcement_sql": 0.0,
        },
    ], now


def test_ranks_within_the_pool_and_never_exceeds_the_weight() -> None:
    rows, now = _rows()
    folded = {
        # The rows name no namespace: each fold row is under the empty name.
        ("", "a", "-", "generic", "memory-generic"): Folded(1000, now),
        ("", "a", "-", "specific", "memory-specific"): Folded(30, now),
    }
    holds = {
        hold_key(r): Hold(pinned=False, held=False, memory_id=f"memory-{r['memory_key']}")
        for r in rows
    }
    for r in rows:
        r["reinforcement_base"] = 1
    changed = apply_folded_reinforcement(
        rows, folded, weight=0.15, half_life_days=90, holds=holds, now=now
    )
    assert changed == 3
    g, s, f = (r["reinforcement_sql"] for r in rows)
    assert g > s > f and g <= 0.15 and abs(g + s + f) < 1e-9
    # rank_score moved by the difference against the SQL's absolute boost
    assert abs(rows[0]["rank_score"] - (0.60 - 0.5 + g)) < 1e-9
    assert abs(rows[1]["rank_score"] - (0.65 - 0.5 + s)) < 1e-9


def test_no_fold_rows_still_scales_the_sql_bases() -> None:
    rows, now = _rows()
    changed = apply_folded_reinforcement(rows, {}, weight=0.1, half_life_days=90, holds={}, now=now)
    g, s, f = (r["reinforcement_sql"] for r in rows)
    assert changed == 3 and g > s > f and abs(g + s + f) < 1e-9


def _boosts(rows, holds, now, eligible=None) -> dict[str, float]:
    apply_folded_reinforcement(
        rows, {}, weight=0.15, half_life_days=90, holds=holds, eligible=eligible, now=now
    )
    return {r["memory_key"]: r["reinforcement_sql"] for r in rows}


def test_a_pinned_and_a_verified_row_with_no_folded_row_take_their_hold() -> None:
    """A restatement raises the count a row is written with, so a row the fold never
    wrote has a boost to hold too: at a base of 5, the pinned row takes none and the
    verified one keeps it at any age."""
    rows, now = _rows()
    for r in rows:
        r["reinforcement_base"] = 5
        r["last_reinforced_base"] = now - timedelta(days=900)
    pinned, verified, plain = rows
    holds = {
        hold_key(pinned): Hold(pinned=True, held=False),
        hold_key(verified): Hold(pinned=False, held=True),
    }
    boosts = _boosts(rows, holds, now)
    assert boosts["generic"] == 0.0 and pinned["rank_score"] == 0.60 - 0.5
    assert boosts["specific"] > 0.07 > 0 > boosts["fresh"]


def test_pinned_row_moves_no_other() -> None:
    rows, now = _rows()
    held = {hold_key(rows[0]): Hold(pinned=True, held=False)}
    with_pinned = _boosts(rows, held, now)
    alone = _boosts(_rows()[0][1:], {}, now)
    assert with_pinned == {"generic": 0.0, **alone}


def test_a_row_whose_class_may_earn_no_boost_counts_as_an_unused_one() -> None:
    """The extracted row, the most used, ties with the unused statement: the step after the
    fetch lifts it neither above the used statement nor above the unused one."""
    rows, now = _rows()
    for r, source_class in zip(rows, ("extracted", "asserted", "observed"), strict=True):
        r["source_class"] = source_class
    boosts = _boosts(rows, {}, now, eligible=["asserted", "observed"])
    unused = _rows()[0]
    unused[0]["reinforcement_base"] = 1
    assert boosts == _boosts(unused, {}, now)
    assert boosts["generic"] == boosts["fresh"] < 0 < boosts["specific"]

"""The usage fold keeps a row for each memory it folds, so a fold of one memory never
replaces another's, on clickhouse-local against the table's own definition.

A key the writer holds in two sessions is two memories under one agent, user and key. A
reader scoped to one session is served one copy and not the other. When the fold's table
keeps one row an identity, the copy folded last replaces the other's row, so the served
copy's rank would tell whether the hidden copy was used since."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.memory.app import reinforcement as R
from server.memory.store.reads import Hold, hold_key
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "n"
NOW = datetime(2026, 9, 16)
# The key `k` in the reader's session and in another, and the key `j` in the reader's.
SEEN = "6b47c9b7-0000-0000-0000-000000000001"
HIDDEN = "6b47c9b7-0000-0000-0000-000000000002"
OTHER = "6b47c9b7-0000-0000-0000-000000000003"


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("memory_reinforcement"))


async def _fold(kept: KeptCH, key: str, memory_id: str, count: int, version: int) -> None:
    """One row as the fold writes it (`usage_fold._fold_reinforcement_rows`)."""
    await R.insert_reinforcement_rows(
        [
            R.build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent="a",
                user_id="u",
                memory_key=key,
                memory_id=memory_id,
                reinforcement_count=count,
                last_reinforced_at=NOW - timedelta(days=1),
                version=version,
            )
        ],
        ch=kept,
    )


def _row(key: str, session: str) -> dict[str, Any]:
    return {
        "namespace": NS,
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "memory_key": key,
        "reinforcement_base": 1,
        "created_at": NOW - timedelta(days=30),
        "rank_score": 0.5,
        "reinforcement_sql": 0.0,
    }


async def _ranked(kept: KeptCH) -> tuple[list[int], list[tuple[str, float]]]:
    """The reader's rows of session `s1`, `k` and `j`, as the fact leg ranks them: each
    row's folded count and the rows best first with their scores."""
    rows = [_row("k", "s1"), _row("j", "s1")]
    holds = {
        hold_key(rows[0]): Hold(pinned=False, held=False, memory_id=SEEN),
        hold_key(rows[1]): Hold(pinned=False, held=False, memory_id=OTHER),
    }
    folded = await R.fetch_reinforcement(kept, org=ORG, namespace=NS, memory_keys=["k", "j"])
    counts = [p.n for p in R._plan_rows(rows, folded, holds)]
    R.apply_folded_reinforcement(
        rows, folded, weight=0.15, half_life_days=90.0, holds=holds, now=NOW
    )
    order = sorted(rows, key=lambda r: -float(r["rank_score"]))
    return counts, [(str(r["memory_key"]), round(float(r["rank_score"]), 9)) for r in order]


async def test_a_served_rows_rank_does_not_move_with_a_hidden_copys_fold(
    kept: KeptCH,
) -> None:
    """The fold wrote 50 for the reader's copy of `k` and 5 for `j`, then 3 for the copy
    of `k` in session `s2`, which the reader is not served. Fails when the reader's copy
    loses its own 50 once the hidden copy is folded after it: its count falls to its
    write's 1 and it ranks below `j`, so its rank tells that the hidden copy was used."""
    await _fold(kept, "k", SEEN, 50, version=1)
    await _fold(kept, "j", OTHER, 5, version=2)
    before = await _ranked(kept)
    assert before[0] == [50, 5]
    await _fold(kept, "k", HIDDEN, 3, version=3)
    assert await _ranked(kept) == before
    # And once the table's parts have merged.
    await kept.execute("OPTIMIZE TABLE loom.memory_reinforcement FINAL")
    assert await _ranked(kept) == before

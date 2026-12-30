"""Which folded row the fact leg's reinforcement boost takes (`reinforcement.takes_fold`).

`loom.memory_reinforcement` holds one row per (namespace, agent, user_id, memory_key), with
no session and no label column, the values of the memory the fold wrote last. Two memories
share that row: a key the writer holds in two sessions, which a reader whose labels admit
one copy and not the other can be served apart, and copies under two label sets in the
derived shadow. A row of the namespace takes the folded row written for the memory it holds,
which the holds read names, or one that names no memory by its identity; a row of the
shadow takes none, so its rank never moves with a copy its reader is not served."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.app import reinforcement as R
from server.memory.app.retrieval import vector_search
from server.memory.store.reads import Hold, hold_key
from server.settings import settings
from tests.unit.test_memory_search_service import StubCH, _q

NOW = datetime(2026, 9, 16)
SEEN = "6b47c9b7-0000-0000-0000-000000000001"
HIDDEN = "6b47c9b7-0000-0000-0000-000000000002"
OTHER = "6b47c9b7-0000-0000-0000-000000000003"
# The id a fold row carries when a build before the fold stamped the id wrote it.
NO_MEMORY = "00000000-0000-0000-0000-000000000000"


def _row(key: str, session: str, namespace: str = "n") -> dict[str, Any]:
    return {
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": session,
        "memory_key": key,
        "reinforcement_base": 1,
        "created_at": NOW,
        "rank_score": 0.5,
        "reinforcement_sql": 0.0,
    }


def _hold(memory_id: str) -> Hold:
    return Hold(pinned=False, held=False, memory_id=memory_id)


def _counts(rows: list[dict[str, Any]], folded: dict, holds: dict) -> list[int]:
    return [p.n for p in R._plan_rows(rows, folded, holds)]


def test_a_row_takes_no_fold_written_for_another_memory_of_its_identity() -> None:
    """The key in two sessions is two memories under one fold identity, the fold last
    written for the copy in `s2`, under labels the reader does not hold. Fails when the
    reader's copy in `s1` ranks by that copy's count (`[50, 50]`)."""
    seen, other = _row("k", "s1"), _row("k", "s2")
    folded = {("a", "-", "k"): R.Folded(50, NOW, HIDDEN)}
    holds = {hold_key(seen): _hold(SEEN), hold_key(other): _hold(HIDDEN)}
    assert _counts([seen, other], folded, holds) == [1, 50]
    # The reader's copy alone ranks as it does with the other copy missing.
    assert _counts([seen], folded, {hold_key(seen): _hold(SEEN)}) == [1]


def test_a_shadow_row_takes_no_fold_of_the_namespaces_row_at_its_identity() -> None:
    """The leg reads the folded rows of the requested namespace (`fetch_reinforcement`).
    A labelled row of its derived shadow at the same agent, user and key owns none of them,
    nor a person's kept version there, which keeps the shared row's memory id: the shared
    row may be under labels that person does not hold. Fails when the kept version ranks
    by the shared row's count (`[50]`)."""
    labelled = _row("k", "-", namespace="n~derived")
    other = {("a", "-", "k"): R.Folded(50, NOW, OTHER)}
    assert _counts([labelled], other, {hold_key(labelled): _hold(SEEN)}) == [1]
    kept = _row("k", "-", namespace="n~derived")
    shared = {("a", "-", "k"): R.Folded(50, NOW, SEEN)}
    assert _counts([kept], shared, {hold_key(kept): _hold(SEEN)}) == [1]


def test_a_shadow_rows_rank_does_not_move_with_a_hidden_copys_fold() -> None:
    """The fold keeps one row for a key the writer holds in two sessions of the shadow, the
    reader's copy under its set and another under a set it does not hold, with the values
    of whichever it folded last. Fails when the reader's copy takes its own fold (`[50]`)
    and loses it once the hidden copy is folded after it (`[1]`): its rank would then tell
    whether that copy was used."""
    seen = _row("k", "s1", namespace="n~derived")
    holds = {hold_key(seen): _hold(SEEN)}
    own = {("a", "-", "k"): R.Folded(50, NOW, SEEN)}
    hidden = {("a", "-", "k"): R.Folded(80, NOW, HIDDEN)}
    assert _counts([seen], own, holds) == _counts([seen], hidden, holds) == [1]
    assert _counts([seen], {}, holds) == [1]


def test_a_fold_row_that_names_no_memory_counts_for_a_row_of_the_namespace_alone() -> None:
    """A build before the fold stamped the memory id writes the zero id, which a refold
    replaces. A row of the namespace takes such a row by its identity, as that build ranks
    it, whether or not its hold was read; a row of the shadow takes none. Fails when the
    namespace's row ignores it (`[1]`) or the shadow's takes it (`[50]`)."""
    row = _row("k", "-")
    shadow = _row("k", "-", namespace="n~derived")
    folded = {("a", "-", "k"): R.Folded(50, NOW, NO_MEMORY)}
    assert _counts([row], folded, {hold_key(row): _hold(SEEN)}) == [50]
    assert _counts([row], folded, {}) == [50]
    assert _counts([shadow], folded, {hold_key(shadow): _hold(SEEN)}) == [1]


def test_a_row_whose_hold_was_not_read_proves_no_fold() -> None:
    """A holds read that failed, timed out or found no row names no memory: the row keeps
    its write-time base rather than rank by whichever memory the fold wrote last, when
    that row names one."""
    row = _row("k", "-")
    folded = {("a", "-", "k"): R.Folded(50, NOW, SEEN)}
    assert _counts([row], folded, {}) == [1]
    assert _counts([row], folded, {hold_key(row): _hold("")}) == [1]
    assert _counts([row], folded, {hold_key(row): _hold(SEEN)}) == [50]


@pytest.fixture(autouse=True)
def _codes_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


def _fact_hit(key: str, session: str, rank: float) -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_type": "preference",
        "content_excerpt": key,
        "distance": 0.2,
        "rank_score": rank,
        "namespace": "ns",
        "agent": "bot",
        "user_id": "-",
        "session_id": session,
        "reinforcement_sql": 0.0,
        "reinforcement_base": 1,
        "last_reinforced_base": datetime(2026, 9, 1),
        "created_at": "2026-08-01 00:00:00",
    }


@pytest.mark.asyncio
async def test_the_fact_leg_boosts_a_row_by_the_fold_of_the_memory_its_hold_names() -> None:
    """The keyed read finds `b` folded for the copy in `s2`; the hold read names the
    memory each ranked row holds. Fails when the copy in `s1` takes the other copy's
    count: both copies were boosted alike and `a` alone lost the mean."""
    ch = StubCH()
    ch.query_all_returns.append(
        [_fact_hit("a", "-", 0.8), _fact_hit("b", "s1", 0.7), _fact_hit("b", "s2", 0.7)]
    )
    folded_at = datetime.now(UTC).replace(tzinfo=None)
    ch.query_all_returns.append(
        [
            {
                "agent": "bot",
                "user_id": "-",
                "memory_key": "b",
                "reinforcement_count": 6,
                "last_reinforced_at": folded_at,
                "mid": HIDDEN,
            },
        ]
    )
    ch.query_all_returns.append(
        [
            {
                "namespace": "ns",
                "agent": "bot",
                "user_id": "-",
                "session_id": session,
                "memory_key": key,
                "hold": (False, False),
                "mid": mid,
            }
            for key, session, mid in (("a", "-", OTHER), ("b", "s1", SEEN), ("b", "s2", HIDDEN))
        ]
    )
    out = await vector_search(
        _q(
            search_mode="temporal",
            reinforcement_weight=0.15,
            execution_planes=["fact", "temporal"],
            key_axis=False,
        ),
        ch=ch,
    )
    holds_sql, _ = ch.query_all_calls[2]
    assert "AS mid" in holds_sql
    boost = {
        (h.memory_key, h.session_id): h.score_components["reinforcement"]
        for h in out
        if h.score_components
    }
    assert boost[("b", "s2")] > 0.0
    assert boost[("b", "s1")] == pytest.approx(boost[("a", "-")])
    assert boost[("a", "-")] < 0.0

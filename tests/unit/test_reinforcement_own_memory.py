"""Which folded row the fact leg's reinforcement boost takes (`reinforcement._own_fold`).

`loom.memory_folds` holds one row per memory, under the name the memory is stored in. A key
can be held by several memories under one agent and user: copies in two sessions, which a
reader whose labels admit one copy and not the other is served apart, copies under two label
sets in the derived shadow, and a person's kept version there, which keeps the shared row's
id. A row takes the folded row of the memory its hold names, under its own name, so its rank
never moves with a copy its reader is not served."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.memory.app import reinforcement as R
from server.memory.app.retrieval import vector_search
from server.memory.store.reads import Hold, hold_key
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, FACT_READ, RecordedCH
from tests.unit.test_fact_leg_dedup import _q as _fact_q
from tests.unit.test_memory_search_service import StubCH, _q

NOW = datetime(2026, 9, 16)
SEEN = "6b47c9b7-0000-0000-0000-000000000001"
HIDDEN = "6b47c9b7-0000-0000-0000-000000000002"
OTHER = "6b47c9b7-0000-0000-0000-000000000003"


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


def _fold(namespace: str, key: str, memory_id: str, score: int) -> dict[R.FoldKey, R.Folded]:
    return {(namespace, "a", "-", key, memory_id): R.Folded(score, NOW)}


def _counts(rows: list[dict[str, Any]], folded: dict, holds: dict) -> list[int]:
    return [p.n for p in R._plan_rows(rows, folded, holds)]


def test_a_row_takes_the_fold_of_its_own_memory_and_no_other_copys() -> None:
    """The key in two sessions is two memories, each folded apart, the copy in `s2` under
    labels the reader does not hold. Fails when the reader's copy in `s1` ranks by the
    other copy's count, or loses its own once the other is folded after it (`[1]`)."""
    seen, other = _row("k", "s1"), _row("k", "s2")
    own = _fold("n", "k", SEEN, 30)
    both = own | _fold("n", "k", HIDDEN, 50)
    holds = {hold_key(seen): _hold(SEEN), hold_key(other): _hold(HIDDEN)}
    assert _counts([seen, other], both, holds) == [30, 50]
    # The reader's copy alone ranks as it does with the other copy missing.
    assert _counts([seen], both, {hold_key(seen): _hold(SEEN)}) == [30]
    assert _counts([seen], own, {hold_key(seen): _hold(SEEN)}) == [30]


def test_a_shadow_row_takes_its_own_fold_apart_from_the_namespaces_row_of_its_id() -> None:
    """A person's kept version keeps the shared row's id in the derived shadow. Each takes
    the fold of the credits recorded under its own name. Fails when the kept version takes
    no fold (`[1, 9]`) or the shared row's (`[9, 9]`)."""
    kept, shared = _row("k", "-", namespace="n~derived"), _row("k", "-")
    holds = {hold_key(kept): _hold(SEEN), hold_key(shared): _hold(SEEN)}
    folded = _fold("n~derived", "k", SEEN, 5) | _fold("n", "k", SEEN, 9)
    assert _counts([kept, shared], folded, holds) == [5, 9]
    # Neither lends the other its count.
    assert _counts([kept], _fold("n", "k", SEEN, 9), holds) == [1]
    assert _counts([shared], _fold("n~derived", "k", SEEN, 5), holds) == [1]


def test_a_shadow_rows_rank_does_not_move_with_a_hidden_copys_fold() -> None:
    """The reader's copy of the key in the shadow under its set, and another copy there
    under a set it does not hold. Fails when the reader's copy takes the hidden copy's
    count (`[80]`) or loses its own once the hidden copy is folded (`[1]`)."""
    seen = _row("k", "s1", namespace="n~derived")
    holds = {hold_key(seen): _hold(SEEN)}
    own = _fold("n~derived", "k", SEEN, 50)
    hidden = _fold("n~derived", "k", HIDDEN, 80)
    assert _counts([seen], own, holds) == _counts([seen], own | hidden, holds) == [50]
    assert _counts([seen], hidden, holds) == _counts([seen], {}, holds) == [1]


def test_a_row_whose_hold_was_not_read_proves_no_fold() -> None:
    """A holds read that found no row names no memory: the row keeps its write-time base.
    A holds read that failed cuts the fold read too (`search._fold_reinforcement_into_rows`),
    so every row keeps its base there."""
    row = _row("k", "-")
    folded = _fold("n", "k", SEEN, 50)
    assert _counts([row], folded, {}) == [1]
    assert _counts([row], folded, {hold_key(row): _hold("")}) == [1]
    assert _counts([row], folded, {hold_key(row): _hold(SEEN)}) == [50]


@pytest.fixture(autouse=True)
def _codes_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


def _fact_hit(key: str, session: str, rank: float, namespace: str = "ns") -> dict[str, Any]:
    return {
        "memory_key": key,
        "memory_type": "preference",
        "content_excerpt": key,
        "distance": 0.2,
        "rank_score": rank,
        "namespace": namespace,
        "agent": "bot",
        "user_id": "-",
        "session_id": session,
        "reinforcement_sql": 0.0,
        "reinforcement_base": 1,
        "last_reinforced_base": datetime(2026, 9, 1),
        "created_at": "2026-08-01 00:00:00",
    }


@pytest.mark.asyncio
async def test_the_fact_leg_boosts_each_row_by_the_fold_of_the_memory_its_hold_names() -> None:
    """The keyed read asks for the identities of the ranked rows under the names they are
    stored in, and finds `b` folded for the copy in `s2` and the labelled `c` of the shadow
    folded for itself; the hold read names the memory each ranked row holds. Fails when the
    copy in `s1` takes the other copy's count (both copies boosted alike), or the shadow's
    row takes none (`c` below zero)."""
    ch = StubCH()
    ch.query_all_returns.append(
        [
            _fact_hit("a", "-", 0.8),
            _fact_hit("b", "s1", 0.7),
            _fact_hit("b", "s2", 0.7),
            _fact_hit("c", "-", 0.7, namespace="ns~derived"),
        ]
    )
    folded_at = datetime.now(UTC).replace(tzinfo=None)
    ch.query_all_returns.append(
        [
            {
                "namespace": namespace,
                "agent": "bot",
                "user_id": "-",
                "memory_key": key,
                "mid": mid,
                "reinforcement_count": 6,
                "last_reinforced_at": folded_at,
            }
            for namespace, key, mid in (("ns", "b", HIDDEN), ("ns~derived", "c", SEEN))
        ]
    )
    ch.query_all_returns.append(
        [
            {
                "namespace": namespace,
                "agent": "bot",
                "user_id": "-",
                "session_id": session,
                "memory_key": key,
                "hold": (False, False),
                "mid": mid,
            }
            for namespace, key, session, mid in (
                ("ns", "a", "-", OTHER),
                ("ns", "b", "s1", SEEN),
                ("ns", "b", "s2", HIDDEN),
                ("ns~derived", "c", "-", SEEN),
            )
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
    fold_sql, fold_params = ch.query_all_calls[1]
    assert f"FROM {R.TABLE}" in fold_sql
    assert fold_params["idents"] == [
        ("ns", "bot", "-", "a"),
        ("ns", "bot", "-", "b"),
        ("ns~derived", "bot", "-", "c"),
    ]
    holds_sql, _ = ch.query_all_calls[2]
    assert "AS mid" in holds_sql
    boost = {
        (h.memory_key, h.session_id): h.score_components["reinforcement"]
        for h in out
        if h.score_components
    }
    assert boost[("b", "s2")] > 0.0
    assert boost[("c", "-")] == pytest.approx(boost[("b", "s2")])
    assert boost[("b", "s1")] == pytest.approx(boost[("a", "-")])
    assert boost[("a", "-")] < 0.0


def _stored(namespace: str, session: str, label_set: int = 0) -> str:
    """One row of agent `a` and user `u1` under `namespace` and `session`, its vector the
    query's."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at, last_reinforced_at,"
        " label_set_id)"
        f" SELECT 'o', '{namespace}', 'a', 'u1', '{session}', 'k', 'semantic', 'private',"
        " 'text', arrayWithConstant(3072, toFloat32(0.1)),"
        " arrayWithConstant(3072, toFloat32(0.1)), 'fake', 3072, 1, toDateTime(0),"
        f" toDateTime(0), toDateTime(0), {label_set}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_fact_reads_rows_name_the_identity_their_hold_and_fold_are_read_by() -> None:
    """The holds read and the fold match a ranked row by `hold_key`: the namespace it is
    stored in, its agent, user, session and key. Fails when the fact read's rows, as the
    statement answers them, leave one of those out or name the namespace the search was
    sent to in place of the stored one."""
    ch = RecordedCH(*EMBEDDINGS, _stored("n", "s1"), _stored("n~derived", "s2", label_set=12))
    label = LabelScope(targets=("n",), org="o", shadows={"n~derived": (12,)})
    await vector_search(_fact_q(query_vec=[0.1] * 3072, label=label), ch=ch)
    read = next(rows for sql, _, rows in ch.answers if FACT_READ in sql)
    assert sorted(hold_key(r) for r in read) == [
        ("n", "a", "u1", "s1", "k"),
        ("n~derived", "a", "u1", "s2", "k"),
    ]

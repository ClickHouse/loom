"""Which folded row the fact leg's reinforcement boost takes (`reinforcement.takes_fold`).

`loom.memory_reinforcement` holds one row per (namespace, agent, user_id, memory_key), with
no session and no label column, the values of the memory the fold wrote last. Two memories
share that row: a key the writer holds in two sessions, which a reader whose labels admit
one copy and not the other can be served apart, and copies under two label sets in the
derived shadow. A row of the namespace takes the folded row written for the memory it holds,
which the holds read names, and no row that names no memory; a row of the shadow takes
none, so its rank never moves with a copy its reader is not served."""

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
    folded = {("n", "a", "-", "k"): R.Folded(50, NOW, HIDDEN)}
    holds = {hold_key(seen): _hold(SEEN), hold_key(other): _hold(HIDDEN)}
    assert _counts([seen, other], folded, holds) == [1, 50]
    # The reader's copy alone ranks as it does with the other copy missing.
    assert _counts([seen], folded, {hold_key(seen): _hold(SEEN)}) == [1]


def test_a_shadow_row_takes_no_fold_of_the_namespaces_row_at_its_identity() -> None:
    """A folded row is keyed by the namespace it was written under (`fetch_reinforcement`).
    A labelled row of the derived shadow at the same agent, user and key takes none of the
    namespace's, nor a person's kept version there, which keeps the shared row's memory id:
    the shared row may be under labels that person does not hold. Fails when the kept
    version ranks by the shared row's count (`[50]`)."""
    labelled = _row("k", "-", namespace="n~derived")
    other = {("n", "a", "-", "k"): R.Folded(50, NOW, OTHER)}
    assert _counts([labelled], other, {hold_key(labelled): _hold(SEEN)}) == [1]
    kept = _row("k", "-", namespace="n~derived")
    shared = {("n", "a", "-", "k"): R.Folded(50, NOW, SEEN)}
    assert _counts([kept], shared, {hold_key(kept): _hold(SEEN)}) == [1]


def test_a_shadow_rows_rank_does_not_move_with_a_hidden_copys_fold() -> None:
    """The fold keeps one row for a key the writer holds in two sessions of the shadow, the
    reader's copy under its set and another under a set it does not hold, with the values
    of whichever it folded last. Fails when the reader's copy takes its own fold (`[50]`)
    and loses it once the hidden copy is folded after it (`[1]`): its rank would then tell
    whether that copy was used."""
    seen = _row("k", "s1", namespace="n~derived")
    holds = {hold_key(seen): _hold(SEEN)}
    own = {("n~derived", "a", "-", "k"): R.Folded(50, NOW, SEEN)}
    hidden = {("n~derived", "a", "-", "k"): R.Folded(80, NOW, HIDDEN)}
    assert _counts([seen], own, holds) == _counts([seen], hidden, holds) == [1]
    assert _counts([seen], {}, holds) == [1]


def test_a_fold_row_that_names_no_memory_counts_for_no_row() -> None:
    """A build before the fold stamped the memory id wrote the zero id. Such a row may hold
    any copy's use: the key in `s1` and `s2`, the copy in `s2` under a removal the reader
    does not hold, folded into one row of 50. Fails when the reader's copy in `s1` ranks by
    it (`[50]`), with its hold read or not, or a row of the shadow does."""
    seen, hidden = _row("k", "s1"), _row("k", "s2")
    shadow = _row("k", "-", namespace="n~derived")
    folded = {
        ("n", "a", "-", "k"): R.Folded(50, NOW, NO_MEMORY),
        ("n~derived", "a", "-", "k"): R.Folded(50, NOW, NO_MEMORY),
    }
    assert _counts([seen], folded, {hold_key(seen): _hold(SEEN)}) == [1]
    assert _counts([seen], folded, {}) == [1]
    holds = {hold_key(seen): _hold(SEEN), hold_key(hidden): _hold(HIDDEN)}
    assert _counts([seen, hidden], folded, holds) == [1, 1]
    assert _counts([shadow], folded, {hold_key(shadow): _hold(SEEN)}) == [1]


def test_a_row_whose_hold_was_not_read_proves_no_fold() -> None:
    """A holds read that found no row names no memory: the row keeps its write-time base
    rather than rank by whichever memory the fold wrote last, when that row names one."""
    row = _row("k", "-")
    folded = {("n", "a", "-", "k"): R.Folded(50, NOW, SEEN)}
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
                "namespace": "ns",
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
    boost = {
        (h.memory_key, h.session_id): h.score_components["reinforcement"]
        for h in out
        if h.score_components
    }
    assert boost[("b", "s2")] > 0.0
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

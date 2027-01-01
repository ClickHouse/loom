"""An inference never outranks a statement by its priors:
per-request personalization arm, provenance-gated boosts, the preference
fallback as a setting, and a decomposed score on every hit."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.datetimes import naive_utc_now
from server.memory.app.retrieval import SearchQuery, search, vector_search
from server.memory.app.retrieval.side_legs import _fetch_unmatched_candidates
from server.memory.store.reads import Hold, HoldKey
from server.settings import settings

UNREAD = ("memory.search", "reinforcement_unread")


class StubCH:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows or []

    async def query_all(self, sql, params=None):
        self.calls.append((sql, params or {}))
        return list(self.rows)


def _row(**kw) -> dict[str, Any]:
    base = dict(
        namespace="n",
        memory_key="k1",
        memory_type="preference",
        content_excerpt="likes tea",
        distance=0.2,
        rank_score=0.95,
        temporal_anchor="",
        temporal_confidence=0.0,
        valid_at="",
        created_at="",
        entities=[],
        source_resource_id="",
        source_class="extracted",
        preference_boost_sql=0.15,
        reinforcement_sql=0.0,
        tag_boost_sql=0.0,
        category_boost_sql=0.0,
        prior_group_sql=0.25,
        hold=(0, 0),
        mid="",
    )
    base.update(kw)
    return base


def _q(**kw) -> SearchQuery:
    base = dict(
        org="o",
        namespace="n",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[0.1, 0.2],
        top_k=5,
        query_text="what tea does the user like",
        search_mode="semantic",
        reinforcement_weight=0.15,
    )
    base.update(kw)
    return SearchQuery(**base)


def _main_sql(ch: StubCH) -> tuple[str, dict[str, Any]]:
    for sql, params in ch.calls:
        if "AS rank_score" in sql and "FROM loom.memory_embeddings" in sql:
            return sql, params
    raise AssertionError("main ranking query not issued")


def test_full_arm_carries_the_preference_fallback_as_a_bound_setting(monkeypatch):

    monkeypatch.setattr(settings, "memory_search_preference_fallback", 0.15)
    ch = StubCH([_row()])
    hits = asyncio.run(vector_search(_q(search_mode="hybrid"), ch=ch))
    sql, params = _main_sql(ch)
    assert "{pref_fallback:Float32}" in sql and params["pref_fallback"] == 0.15
    assert "AS preference_boost_sql" in sql and "AS prior_group_sql" in sql
    assert "e.source_class AS source_class" in sql
    assert hits[0].source_class == "extracted"
    assert hits[0].score_components["preference_boost"] == 0.15
    assert hits[0].score_components["prior_group"] == 0.25
    assert "reinforcement" not in hits[0].score_components  # zero → omitted


def test_fallback_zero_makes_the_boost_intent_gated(monkeypatch):

    monkeypatch.setattr(settings, "memory_search_preference_fallback", 0.0)
    ch = StubCH([_row()])
    asyncio.run(vector_search(_q(search_mode="hybrid", preference_attribute="tea"), ch=ch))
    sql, params = _main_sql(ch)
    assert params["pref_fallback"] == 0.0
    assert (
        "if(has(e.tags, {pref_tag:String}), 0.3," in sql and params["pref_tag"] == "preference:tea"
    )


def test_none_arm_drops_every_user_derived_term_in_every_mode():
    for mode in ("semantic", "rrf", "hybrid", "bm25_hybrid", "lexical", "graph"):
        ch = StubCH([_row()])
        asyncio.run(
            vector_search(
                _q(
                    search_mode=mode,
                    personalization="none",
                    tags=["x"],
                    tags_soft=True,
                    tag_boost=0.3,
                ),
                ch=ch,
            )
        )
        sql, params = _main_sql(ch)
        assert "(0.0) AS preference_boost_sql" in sql, mode
        assert "(0.0) AS reinforcement_sql" in sql, mode
        assert "(0.0) AS tag_boost_sql" in sql, mode
        assert "(0.0) AS prior_group_sql" in sql, mode
        assert "{pref_fallback:Float32}, 0.0)) AS" not in sql, mode
        # Relevance terms survive: cosine still ranks.
        cosine_ranks = "1.0 - distance" in sql or "ORDER BY value_distance" in sql
        assert cosine_ranks or mode == "lexical", mode


def _use_statements(ch: StubCH) -> list[str]:
    """The reads whose answer depends on how much a memory was used."""
    return [sql for sql, _ in ch.calls if "memory_folds" in sql or "FROM loom.memory\n" in sql]


@pytest.fixture
def degraded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The degradations a search names, as (op, what)."""
    named: list[tuple[str, str]] = []
    monkeypatch.setattr(
        search.degradations, "partial", lambda op, what, reason="": named.append((op, what))
    )
    return named


def test_none_reads_no_reinforcement_after_the_fetch(degraded):
    for mode in ("rrf", "hybrid", "bm25_hybrid", "lexical", "graph"):
        full, none = StubCH([_row()]), StubCH([_row()])
        asyncio.run(vector_search(_q(search_mode=mode), ch=full))
        asyncio.run(vector_search(_q(search_mode=mode, personalization="none"), ch=none))
        assert len(_use_statements(full)) == 2, mode  # the folded scores and the holds
        assert _use_statements(none) == [], mode
    assert UNREAD not in degraded


def test_semantic_mode_reads_no_reinforcement():
    ch = StubCH([_row()])
    asyncio.run(vector_search(_q(search_mode="semantic"), ch=ch))
    assert _use_statements(ch) == []


def test_none_orders_the_unmatched_rows_without_use():
    row = _row(confidence=0.4, reinforcement_count=9)
    for arm, order, use in (("full", "reinforcement_count DESC, ", 0.09), ("none", "", 0.0)):
        ch = StubCH([row])
        q = _q(search_mode="hybrid", personalization=arm)
        (hit,) = asyncio.run(_fetch_unmatched_candidates(ch, q, [], limit=5))
        assert f"ORDER BY {order}confidence DESC, freshness DESC" in ch.calls[0][0]
        assert hit.score_components["unmatched_reinforcement"] == use
        assert hit.rank_score == pytest.approx(0.05 * 0.4 + use)


def _ranked(key: str, rank: float, sql_boost: float, base: int) -> dict[str, Any]:
    """A fact row as the fact leg's SQL scored it, with its write-time count."""
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "rank_score": rank,
        "reinforcement_sql": sql_boost,
        "reinforcement_base": base,
        "last_reinforced_base": naive_utc_now(),
        "created_at": "",
    }


def _folded_and_held(
    monkeypatch: pytest.MonkeyPatch, holds: Any
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Two rows the SQL scored with their write-time counts, a fold with counts of 50 and 3,
    and `holds` as the holds read. Returns the rows and the orgs each read was asked for."""
    from server.memory.app import reinforcement

    folds: list[str] = []
    held: list[str] = []

    async def folded(_ch: Any, *, org: str, **_: Any) -> dict[Any, reinforcement.Folded]:
        folds.append(org)
        now = naive_utc_now()
        return {
            ("n", "a", "-", "k1", "00000000-0000-0000-0000-000000000001"): reinforcement.Folded(
                50, now
            ),
            ("n", "a", "-", "k2", "00000000-0000-0000-0000-000000000002"): reinforcement.Folded(
                3, now
            ),
        }

    async def holds_read(org: str, *args: Any, **kw: Any) -> dict[HoldKey, Hold]:
        held.append(org)
        return await holds(org, *args, **kw)

    monkeypatch.setattr(reinforcement, "fetch_reinforcement", folded)
    monkeypatch.setattr(search, "fetch_holds", holds_read)
    return [_ranked("k1", 0.9, 0.08, 9), _ranked("k2", 0.7, 0.01, 2)], folds, held


async def _failing(*_: Any, **__: Any) -> dict[HoldKey, Hold]:
    raise RuntimeError("Code: 159. DB::Exception: Timeout exceeded")


async def _never_answering(*_: Any, **__: Any) -> dict[HoldKey, Hold]:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def _rescored(rows: list[dict[str, Any]]) -> int:
    """`_fold_reinforcement_into_rows` over `rows`, bounded so a read that hangs fails the
    case and does not stop the run."""
    q = _q(search_mode="hybrid")
    return asyncio.run(
        asyncio.wait_for(search._fold_reinforcement_into_rows(StubCH(), q, rows), timeout=5)
    )


@pytest.mark.parametrize("read", [_failing, _never_answering])
def test_an_unread_hold_leaves_every_row_its_write_time_base(monkeypatch, degraded, read):
    """The holds decide which folded row a row takes, so they are read with the fold as one
    read: one that fails, or outlasts its bound, cuts the fold read, and every row keeps the
    score the SQL gave it from its write-time count, whatever the fold holds. Fails when
    the rows are re-scored without their holds (the pool-relative term then replaces each
    row's SQL boost), or when a holds read that never answers holds the search."""
    monkeypatch.setattr(search, "HOLDS_WAIT_S", 0.01)
    rows, _folds, held = _folded_and_held(monkeypatch, read)
    scored = [(r["rank_score"], r["reinforcement_sql"]) for r in rows]
    rescored = _rescored(rows)
    # The holds read was sent and gave no holds: the rows keep their scores for that reason.
    assert held == ["o"]
    assert [(r["rank_score"], r["reinforcement_sql"]) for r in rows] == scored
    assert rescored == 0 and UNREAD in degraded


@pytest.mark.parametrize("free", [0, 1])
def test_the_holds_are_not_read_without_a_free_pool_slot(monkeypatch, degraded, free):
    """An optional read takes no place in the pool's queue ahead of the search's own: the
    holds and the fold are sent together, so with fewer slots free than the two reads
    neither is read, and every row keeps its SQL score. Fails when either read is sent or a
    row is re-scored, or when one free slot is taken as room for both."""
    monkeypatch.setattr(search, "pool_has_room", lambda slots: slots <= free)

    async def answering(*_: Any, **__: Any) -> dict[HoldKey, Hold]:
        return {}

    rows, folds, held = _folded_and_held(monkeypatch, answering)
    scored = [(r["rank_score"], r["reinforcement_sql"]) for r in rows]
    rescored = _rescored(rows)
    assert (folds, held) == ([], [])
    assert [(r["rank_score"], r["reinforcement_sql"]) for r in rows] == scored
    assert rescored == 0 and UNREAD in degraded


@pytest.mark.parametrize("free", [1, 2])
def test_a_pool_stored_in_the_shadow_asks_a_slot_for_its_fold_read_too(monkeypatch, degraded, free):
    """A row of the derived shadow takes the folded row of its own memory under the shadow's
    name, so a pool stored in the shadow alone sends the fold read beside the holds read and
    asks a free slot for each: with one, neither is sent and `reinforcement_unread` is
    named; with two, both are, the fold read under the shadow's name alone. Fails when one
    free slot is taken as room for both, or when the shadow's rows send no fold read."""
    monkeypatch.setattr(search, "pool_has_room", lambda slots: slots <= free)
    held: list[str] = []

    async def holds_read(org: str, *_: Any, **__: Any) -> dict[HoldKey, Hold]:
        held.append(org)
        return {}

    monkeypatch.setattr(search, "fetch_holds", holds_read)
    rows = [
        {**_ranked("k1", 0.9, 0.08, 9), "namespace": "n~derived"},
        {**_ranked("k2", 0.7, 0.01, 2), "namespace": "n~derived"},
    ]
    ch = StubCH()
    q = _q(search_mode="hybrid")
    asyncio.run(asyncio.wait_for(search._fold_reinforcement_into_rows(ch, q, rows), timeout=5))
    # Each fold statement sent, as the names it reads under.
    names = [{ident[0] for ident in params["idents"]} for _sql, params in ch.calls]
    assert (held, names) == ((["o"], [{"n~derived"}]) if free == 2 else ([], []))
    assert (UNREAD in degraded) == (free == 1)


def test_eligibility_gates_priors_on_provenance(monkeypatch):
    ch = StubCH([_row()])
    asyncio.run(
        vector_search(
            _q(
                search_mode="hybrid",
                source_class_boost_eligible=["asserted", "observed"],
                tags=["x"],
                tags_soft=True,
            ),
            ch=ch,
        )
    )
    sql, params = _main_sql(ch)
    assert params["sc_eligible"] == ["asserted", "observed"]
    assert sql.count("has({sc_eligible:Array(String)}, e.source_class)") >= 3
    # The whole prior group (incl. stored confidence) is gated, not just its parts.
    assert (
        "if(has({sc_eligible:Array(String)}, e.source_class), least(" in sql
        or "if(has({sc_eligible:Array(String)}, e.source_class), {confidence_weight:Float32}" in sql
    )


def test_eligibility_gates_the_boost_after_the_fetch_and_the_unmatched_rows_order():
    """Both read the write-time count of a class the setting leaves out, and both rank
    its row as an unused one."""
    used = {"reinforcement_base": 9, "last_reinforced_base": naive_utc_now()}
    asserted = _row(memory_key="k2", source_class="asserted", **used)
    unused = _row(memory_key="k3", source_class="asserted", reinforcement_base=1)
    q = _q(search_mode="hybrid", source_class_boost_eligible=["asserted"])
    hits = asyncio.run(vector_search(q, ch=StubCH([_row(**used), asserted, unused])))
    boost = {h.memory_key: h.score_components.get("reinforcement", 0.0) for h in hits}
    assert boost["k1"] == boost["k3"] < 0 < boost["k2"]

    ch = StubCH()
    asyncio.run(_fetch_unmatched_candidates(ch, q, [], limit=5))
    sql, params = ch.calls[0]
    gate = "if(has({sc_eligible:Array(String)}, e.source_class), e.reinforcement_count, 1)"
    assert f"{gate} AS reinforcement_count" in sql and params["sc_eligible"] == ["asserted"]


def test_no_eligibility_means_no_gate():
    ch = StubCH([_row()])
    asyncio.run(vector_search(_q(), ch=ch))
    sql, params = _main_sql(ch)
    assert "sc_eligible" not in sql and "sc_eligible" not in params


def test_wire_models_carry_personalization_and_source_class():
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit

    s = MemorySearchInput(org="o", namespace="n", query="q")
    assert s.personalization == "full"
    assert (
        MemorySearchInput(org="o", namespace="n", query="q", personalization="none").personalization
        == "none"
    )
    a = MemoryAskInput(org="o", namespace="n", agent="*", query="q", personalization="none")
    assert a.personalization == "none"
    h = _MemorySearchHit(
        memory_key="k", memory_type="semantic", content_excerpt="x", distance=0.1, similarity=0.9
    )
    assert h.source_class == ""
    with pytest.raises(ValidationError):
        MemorySearchInput(org="o", namespace="n", query="q", personalization="some")


def test_handler_reads_the_eligible_set_from_settings(monkeypatch):
    from server.memory.app.search.knobs import _source_class_boost_eligible

    monkeypatch.setattr(settings, "memory_search_source_class_boost_eligible", "")
    assert _source_class_boost_eligible() is None
    monkeypatch.setattr(
        settings,
        "memory_search_source_class_boost_eligible",
        "asserted, observed ,imported",
    )
    assert _source_class_boost_eligible() == ["asserted", "observed", "imported"]


def test_profile_fold_is_derived_not_asserted():
    from server.memory.api.models_profile import ProfileSetInput
    from server.memory.app.profile import _to_memory_set_input
    from server.memory.domain.provenance import source_class_for

    inp = ProfileSetInput(
        org="o",
        namespace="n",
        agent="-",
        user_id="u1",
        label="consolidated_profile",
        value="Prefers terse answers.",
        source_trace="profile.fold:consolidated_profile",
    )
    mset = _to_memory_set_input(inp, label=inp.label, value=inp.value, char_limit=8192)
    assert mset.source_trace == "profile.fold:consolidated_profile"
    assert (
        source_class_for(default="asserted", requested=None, source_trace=mset.source_trace)
        == "derived"
    )
    # A client persona with no trace stays a statement.
    plain = _to_memory_set_input(
        ProfileSetInput(org="o", namespace="n", agent="a", label="persona", value="v"),
        label="persona",
        value="v",
        char_limit=8192,
    )
    assert plain.source_trace == ""
    assert source_class_for(default="asserted", requested=None, source_trace="") == "asserted"

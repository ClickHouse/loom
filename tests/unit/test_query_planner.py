import pytest

from server.memory.domain.query_planner import estimate_memory_search_work, plan_memory_search


def test_planner_promotes_needle_to_bm25_with_pool() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="needle",
        resolved_dates=[],
        entity_count=2,
        sub_query_count=0,
    )

    assert plan.search_mode == "bm25_hybrid"
    assert plan.hyde is False
    assert plan.include_top_n_unmatched == 50
    assert "record" in plan.planes
    assert "lexical" in plan.planes
    assert plan.reason == "needle"


def test_planner_allows_deep_budget_needle_hyde() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="needle",
        resolved_dates=[],
        entity_count=2,
        sub_query_count=0,
        budget_class="deep",
    )

    assert plan.hyde is True
    assert plan.budget_class == "deep"


def test_planner_preserves_explicit_recipe() -> None:
    plan = plan_memory_search(
        current_search_mode="semantic",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        recipe="fast",
        query_shape="needle",
        resolved_dates=[],
        entity_count=2,
        sub_query_count=1,
    )

    assert plan.search_mode == "semantic"
    assert plan.hyde is False
    assert plan.include_top_n_unmatched == 0
    assert plan.planes == ["fact"]
    assert plan.reason == "recipe:fast"


def test_planner_uses_temporal_mode_for_dated_single_fact() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=True,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="single_fact",
        resolved_dates=["2026-06-03"],
        entity_count=0,
        sub_query_count=0,
    )

    assert plan.search_mode == "temporal"
    assert "record" in plan.planes
    assert "temporal" in plan.planes
    assert plan.reason == "date_anchor"


def test_default_rrf_plan_marks_lexical_plane_executable() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=True,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="single_fact",
        resolved_dates=[],
        entity_count=0,
        sub_query_count=0,
    )

    assert plan.search_mode == "rrf"
    assert "lexical" in plan.planes


def test_preference_attribute_enables_record_plane() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=True,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="single_fact",
        resolved_dates=[],
        preference_attribute="theme",
        entity_count=0,
        sub_query_count=0,
    )

    assert plan.search_mode == "bm25_hybrid"
    assert "record" in plan.planes
    assert "lexical" in plan.planes
    assert plan.reason == "preference_attribute"


def test_explicit_temporal_mode_keeps_record_plane() -> None:
    plan = plan_memory_search(
        current_search_mode="temporal",
        current_hyde=True,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="single_fact",
        resolved_dates=["2026-06-03"],
        entity_count=0,
        sub_query_count=0,
    )

    assert plan.search_mode == "temporal"
    assert "record" in plan.planes
    assert "temporal" in plan.planes
    assert plan.reason == "caller_temporal"


def test_unmatched_pool_is_explicit_plane() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=True,
        current_include_top_n_unmatched=25,
        current_rerank="",
        query_shape="single_fact",
        resolved_dates=[],
        entity_count=0,
        sub_query_count=0,
    )

    assert "unmatched" in plan.planes


def test_work_estimate_counts_agentic_fanout() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=False,
        current_include_top_n_unmatched=25,
        current_rerank="",
        query_shape="aggregational",
        resolved_dates=[],
        entity_count=2,
        sub_query_count=3,
    )

    est = estimate_memory_search_work(
        plan,
        namespace_count=2,
        top_k=5,
        pool_top_k=15,
        sub_query_count=3,
        entity_count=2,
        graph_triples_enabled=False,
        external_rerank_enabled=True,
        llm_rerank=True,
    )

    assert est["namespace_count"] == 2
    assert est["vector_queries"] == 10
    assert est["embedding_calls"] == 6
    assert est["llm_calls"] == 1  # the LLM reranker; enrichment is the deterministic parser
    assert est["candidate_pool"] > 30


def test_a_rerank_service_is_no_llm_call_in_the_estimate() -> None:
    plan = plan_memory_search(
        current_search_mode="rrf",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="",
        resolved_dates=[],
    )

    def llm_calls(**rerank: bool) -> int:
        est = estimate_memory_search_work(plan, namespace_count=1, top_k=5, pool_top_k=15, **rerank)
        return int(est["llm_calls"])

    assert llm_calls(external_rerank_enabled=True) == 0  # builtin:cohere, a configured endpoint
    assert llm_calls(external_rerank_enabled=True, llm_rerank=True) == 1  # builtin:openai


def test_recipe_does_not_clobber_caller_set_fields() -> None:
    """A recipe supplies defaults; explicit caller values win.

    `{"recipe": "quality", "hyde": false}` runs with hyde=False. An
    unconditional `model_copy(update=...)` would discard half the request with
    no signal to the caller, and the downstream guard in `handle_memory_search`
    (which reads `caller_hyde_explicit`) would pass the request on the
    clobbered True. It would also make the recipe impossible to bisect:
    disabling a leg per request would appear to change nothing.
    """
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.query_plan import _apply_search_recipe

    pinned = MemorySearchInput(
        org="o",
        namespace="n",
        query="q",
        recipe="quality",
        hyde=False,  # explicit, must survive
        search_mode="rrf",  # explicit, must survive
    )
    out = _apply_search_recipe(pinned)
    assert out.hyde is False
    assert out.search_mode == "rrf"
    # A knob the caller left alone still gets the recipe's default.
    assert out.include_top_n_unmatched == 50


def test_recipe_still_applies_unset_fields() -> None:
    """The fix must not turn recipes into no-ops."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.query_plan import _apply_search_recipe

    bare = MemorySearchInput(org="o", namespace="n", query="q", recipe="quality")
    out = _apply_search_recipe(bare)
    assert out.search_mode == "bm25_hybrid"
    assert out.hyde is True
    assert out.include_top_n_unmatched == 50


def test_explicit_zero_beats_the_quality_floor() -> None:
    """`quality` raises include_top_n_unmatched to 50 via max(), which would
    otherwise silently override a deliberate 0 — an explicit value equal to the
    field default still counts as set, so it survives."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.query_plan import _apply_search_recipe

    out = _apply_search_recipe(
        MemorySearchInput(
            org="o",
            namespace="n",
            query="q",
            recipe="quality",
            include_top_n_unmatched=0,
        )
    )
    assert out.include_top_n_unmatched == 0


def test_every_recipe_respects_a_pinned_search_mode() -> None:
    """Whatever the recipe, a caller-set search_mode is never overwritten."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.query_plan import _apply_search_recipe

    for recipe in ("fast", "balanced", "quality", "verbatim", "code", "temporal", "graph"):
        out = _apply_search_recipe(
            MemorySearchInput(
                org="o",
                namespace="n",
                query="q",
                recipe=recipe,
                search_mode="lexical",
            )
        )
        assert out.search_mode == "lexical", f"{recipe} clobbered search_mode"


# --- an identifier in the query is a lexical query ---------


def test_identifier_tokens_catch_uuids_hashes_and_mixed_ids_not_prose() -> None:
    from server.memory.domain.query_planner import identifier_tokens

    assert identifier_tokens("Find the value for key cd613e30-d8f1-4adf-91b7-584a2265b1f5") == [
        "cd613e30-d8f1-4adf-91b7-584a2265b1f5"
    ]
    assert identifier_tokens("what changed in 3650f447a1b2c3d4e5f6?") == ["3650f447a1b2c3d4e5f6"]
    assert identifier_tokens("is r20260825 still the signing kid?") == ["r20260825"]
    assert identifier_tokens("what do we know about PR 109741") == ["109741"]
    assert identifier_tokens("what did I say about the Chicago trip in 2026?") == []
    assert identifier_tokens("released on 2026-09-12 as v2.1") == []
    assert identifier_tokens("") == []


def test_identifier_query_on_an_unpinned_semantic_default_fuses_lexical() -> None:
    plan = plan_memory_search(
        current_search_mode="semantic",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_text="value for key cd613e30-d8f1-4adf-91b7-584a2265b1f5",
        mode_pinned=False,
    )
    assert plan.search_mode == "bm25_hybrid"
    assert "lexical" in plan.planes and plan.reason == "identifier"
    assert plan.include_top_n_unmatched == 30


def test_identifier_rule_yields_to_a_pinned_mode_a_recipe_and_prose() -> None:
    pinned = plan_memory_search(
        current_search_mode="semantic",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_text="key cd613e30-d8f1-4adf-91b7-584a2265b1f5",
        mode_pinned=True,
    )
    assert pinned.search_mode == "semantic" and pinned.reason == "caller"
    recipe = plan_memory_search(
        current_search_mode="semantic",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        recipe="fast",
        query_text="key cd613e30-d8f1-4adf-91b7-584a2265b1f5",
        mode_pinned=False,
    )
    assert recipe.search_mode == "semantic" and recipe.planes == ["fact"]
    prose = plan_memory_search(
        current_search_mode="semantic",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_text="what hobbies do they enjoy",
        mode_pinned=False,
    )
    assert prose.search_mode == "semantic" and prose.reason == "caller"
    # Already lexical: nothing to add, the caller's route stands.
    lex = plan_memory_search(
        current_search_mode="lexical",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_text="key cd613e30-d8f1-4adf-91b7-584a2265b1f5",
        mode_pinned=False,
    )
    assert lex.search_mode == "lexical" and lex.reason == "caller_lexical"


@pytest.mark.parametrize("key", ["accounts/invoices/review-plan", "decision:cf8e55e7b6a36d73"])
def test_named_lookup_distinguishes_the_key_from_a_note_that_links_to_it(key: str) -> None:
    from types import SimpleNamespace

    from server.memory.domain.query_planner import named_lookup, pin_identifier_hits

    lookup = named_lookup(f" {key} ")
    assert lookup is not None
    assert not lookup.matches("accounts/invoices/other", "Read " + key)
    assert not lookup.matches(key + "/latest", "")
    assert not lookup.matches(key.upper(), "")
    assert lookup.matches(key, "")

    def row(k: str, text: str, score: float) -> SimpleNamespace:
        return SimpleNamespace(
            memory_key=k, content_excerpt=text, rank_score=score, score_components={}
        )

    hits = [row("reference", key, 0.8), row(key, "Invoice policy", 0.2)]
    assert pin_identifier_hits(hits, [], lookup=lookup) == 1
    assert [h.memory_key for h in hits] == [key, "reference"]
    assert hits[0].rank_score > hits[1].rank_score
    only = row(key, "", 0.1)
    assert pin_identifier_hits([only], [], lookup=lookup) == 1
    assert only.score_components["named_match"] == 1.0
    assert only.rank_score == 0.1


def test_absent_path_does_not_displace_an_identifier_lookup() -> None:
    from types import SimpleNamespace

    from server.memory.domain.query_planner import (
        identifier_tokens,
        named_lookup,
        pin_identifier_hits,
    )

    key = "tracker/INC381947"
    hits = [
        SimpleNamespace(
            memory_key="other", content_excerpt="", rank_score=0.8, score_components={}
        ),
        SimpleNamespace(
            memory_key="notes",
            content_excerpt="INC381947 closed",
            rank_score=0.2,
            score_components={},
        ),
    ]
    assert pin_identifier_hits(hits, identifier_tokens(key), lookup=named_lookup(key)) == 1
    assert hits[0].memory_key == "notes"
    assert hits[0].score_components["identifier_match"] == 1
    assert "named_match" not in hits[0].score_components


def test_alert_and_symptom_must_both_match_the_same_fact() -> None:
    from server.memory.domain.query_planner import verified_phrase

    both = verified_phrase("AccountSweep spike in inbound logs")
    assert both is not None and both.verified_only
    assert both.matches("", "When AccountSweep fires, look for a SPIKE in inbound logs.")
    assert both.matches("ops/AccountSweep", "A spike in inbound logs indicates a retry.")
    assert not both.matches("", "AccountSweeper reports a spike in inbound logs.")
    assert not both.matches("ops/AccountSweep", "A spike in outbound logs indicates a retry.")
    assert not both.matches("ops/accountsweep", "A spike in inbound logs indicates a retry.")
    assert verified_phrase("AccountSweep on the") is None


def test_named_lookup_matches_only_a_whole_symbol_asked_for_alone() -> None:
    from server.memory.domain.query_planner import named_lookup

    for query in (
        "",
        "today",
        "Review",
        "look up AccountSweep",
        "see accounts/plan",
        "decision:abc",
        "decision:CF8E55E7B6A36D73",
        "hint:cf8e55e7b6a36d73",
        "look up decision:cf8e55e7b6a36d73",
        "https://site",
    ):
        assert named_lookup(query) is None
    lookup = named_lookup("AccountSweep")
    assert lookup is not None
    assert lookup.matches("alerts/AccountSweep", "")
    assert lookup.matches("alerts/runbook", "When AccountSweep fires, check the balance.")
    assert not lookup.matches("alerts/AccountSweeper", "when AccountSweep_old fires")
    assert not lookup.matches("alerts/accountsweep", "when accountSweep fires")


def test_a_key_path_can_reach_outside_the_pool_unless_the_recipe_or_request_forbids_it() -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.key_match import _arm, search_lookup

    inp = MemorySearchInput(org="o", namespace="n", query="a/b/c-d", key_match_mode="gated")
    assert _arm(inp) == ("always", [])
    assert search_lookup(inp.model_copy(update={"min_similarity": 0.9})) is not None
    for update in ({"key_match": False}, {"key_match_mode": "off"}, {"recipe": "fast"}):
        limited = inp.model_copy(update=update)
        assert _arm(limited) is None
        assert search_lookup(limited) is None


def test_the_model_cannot_pin_its_retry_query_in_the_original_answer() -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.key_match import search_lookup

    req = MemorySearchInput(org="o", namespace="n", query="AccountSweep")
    assert search_lookup(req) is not None
    retry = req.model_copy(update={"_pass_depth": 1, "_merged_into_parent": True})
    assert search_lookup(retry) is None


def test_only_a_verified_fact_can_answer_a_short_phrase_verbatim() -> None:
    from types import SimpleNamespace

    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.key_match import search_lookup
    from server.memory.domain.query_planner import pin_identifier_hits

    def row(text: str, *, verified: bool = True, source: str = "fact") -> SimpleNamespace:
        return SimpleNamespace(
            memory_key="alerts/runbook",
            content_excerpt=text,
            source=source,
            verified=verified,
            status="active",
            rank_score=0.25,
            score_components={},
        )

    text = "If there is a spike in inbound logs, check retries first."
    first = row(text)
    rows = [
        row(text, verified=False),
        row(text.replace("logs", "logstores")),
        row(text.replace("inbound", "outbound")),
        row(text, source="chunk"),
        first,
    ]
    req = MemorySearchInput(org="o", namespace="n", query="Spike in inbound logs")
    lookup = search_lookup(req)
    assert pin_identifier_hits(rows, [], lookup=lookup) == 1
    assert rows[0] is first
    assert not any(h.score_components for h in rows[1:])
    assert search_lookup(req.model_copy(update={"min_similarity": 0.97})) is not None
    for query in ("the", "are you", "what is the", "two + three = five", "a/" * 500):
        assert search_lookup(req.model_copy(update={"query": query})) is None


def test_pin_identifier_hits_lifts_exact_matches_above_every_neighbour() -> None:
    from types import SimpleNamespace

    from server.memory.domain.query_planner import pin_identifier_hits

    def hit(key: str, text: str, score: float) -> SimpleNamespace:
        return SimpleNamespace(
            memory_key=key,
            content_excerpt=text,
            rank_score=score,
            score_components={"rank_score": score},
        )

    ident = "cd613e30-d8f1-4adf-91b7-584a2265b1f5"
    hits = [
        hit("kv_a", "Key: aaaa, Value: bbbb", 0.9),
        hit("kv_b", "Key: cccc, Value: dddd", 0.8),
        hit("kv_c", f"Key: {ident}, Value: eeee", 0.5),
        hit("kv_d", f"the value of {ident.upper()} is eeee", 0.4),
        hit("kv_e", "Key: ffff, Value: gggg", 0.3),
    ]
    assert pin_identifier_hits(hits, [ident]) == 2
    assert [h.memory_key for h in hits] == ["kv_c", "kv_d", "kv_a", "kv_b", "kv_e"]
    assert hits[0].rank_score > hits[1].rank_score > hits[2].rank_score == 0.9
    assert hits[0].score_components["identifier_match"] == 1.0
    assert "identifier_match" not in hits[2].score_components
    # Nothing to do: no identifiers, no matches, or everything matches.
    assert pin_identifier_hits(hits, []) == 0
    assert pin_identifier_hits([hit("x", "plain", 1.0)], [ident]) == 0
    only = [hit("y", f"{ident}", 1.0)]
    assert pin_identifier_hits(only, [ident]) == 1 and only[0].rank_score == 1.0

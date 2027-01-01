"""A supplemental leg (sub-query, set-expansion phrase) runs the main leg's query with its own
vector, text and k, records no plan of its fact statement over the main leg's in the
request's report, nor does a pass merged into its parent's answer, and its hits carry
what the main leg's hits carry."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.llm.embedding_route import Reads
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import supplemental
from server.memory.app.search.vector_legs import _search_query_for
from server.memory.domain.search_types import SearchHit


class _Embedder:
    model_name = "fake-embed"

    async def embed(self, text: str) -> list[float]:
        return [0.5] * 4


def _ctx(**input_kw: Any) -> SimpleNamespace:
    return SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="ns", agent="a", query="main q", **input_kw),
        embedder=_Embedder(),
        reads=Reads.of("o", ("ns",)),
        actual_work={"embedding_calls": 0, "vector_queries": 0},
        namespaces=["ns"],
        effective_entity_filter=[],
        entity_filter_by_ns={},
        identity_by_ns={},
        search_plan=SimpleNamespace(planes=["fact"]),
        reports_vector_legs=True,
        type_scope=None,
        graph_expanded_by_ns={},
        graph_paths_by_ns={},
        triple_matched_by_ns={},
        query_anchor_iso="",
        preference_attribute="",
        recency_intent=False,
        chronological_intent="",
        query_vec=[0.1] * 4,
        pool_top_k=30,
        overlays={},
    )


async def test_the_leg_runs_the_main_query_and_keeps_every_hit_field(monkeypatch) -> None:
    import server.memory.app.retrieval as ms

    seen: list[Any] = []

    async def search(q: Any) -> list[SearchHit]:
        seen.append(q)
        return [
            SearchHit(
                memory_key="k",
                memory_type="semantic",
                content_excerpt="x",
                distance=0.2,
                rank_score=0.8,
                created_at="2026-09-27 10:00:00",
                derived_from=["src"],
                tags=["t"],
            )
        ]

    monkeypatch.setattr(ms, "vector_search", search)
    ctx = _ctx(key_axis=True, include_tags=True)
    hits = await supplemental._supplemental_leg(ctx, "sub q", 7, set())

    assert seen == [
        replace(
            _search_query_for(ctx, "ns"),
            query_vec=[0.5] * 4,
            top_k=7,
            query_text="sub q",
            reports_vector_leg=False,
        )
    ]
    assert seen[0].key_axis is True
    (hit,) = hits
    # the fresh-hit reread reads created_at; the belt and the wire read the tags
    assert hit.created_at == "2026-09-27 10:00:00"
    assert hit.derived_from == ["src"] and hit.tags == ["t"]
    assert hit.rank_score == pytest.approx(0.8) and hit.namespace == "ns"


def test_a_pass_merged_into_its_parent_records_no_plan() -> None:
    """The quality recipe's retry runs the search again with its own query and joins its
    hits to its parent's answer: the report keeps the plans of the parent's statements."""
    ctx = _ctx()
    assert _search_query_for(ctx, "ns").reports_vector_leg is True
    ctx.input = ctx.input.model_copy(update={"_pass_depth": 1, "_merged_into_parent": True})
    assert _search_query_for(ctx, "ns").reports_vector_leg is False

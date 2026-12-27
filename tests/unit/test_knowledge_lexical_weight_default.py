"""`knowledge.search` weighs its BM25 leg at half the vector leg's unless a request sends
`lexical_weight`, the default its measurement chose (docs/benchmarks/results.md, "Document
search: weight of the lexical leg"), and a search's fusion scales that leg alone by it."""

from __future__ import annotations

from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import search_legs
from tests.unit.fusion_fake import DEFAULT_FUSION


def test_a_search_that_sends_no_weight_halves_the_lexical_leg() -> None:
    """Fails when the default leaves the measured value, or the fusion a search reads
    weighs another leg by it."""
    asked = KnowledgeSearchInput(org="o", namespace="n", query="q")
    assert asked.lexical_weight == 0.5
    weights, k = search_legs.read_fusion(asked.lexical_weight)
    assert weights == {**DEFAULT_FUSION.weights, "lexical": 0.5}
    assert k == DEFAULT_FUSION.k


def test_a_sent_weight_of_one_weighs_the_legs_alike() -> None:
    """Fails when a request can no longer ask for the equal weights the default replaced."""
    asked = KnowledgeSearchInput(org="o", namespace="n", query="q", lexical_weight=1.0)
    assert search_legs.read_fusion(asked.lexical_weight) == DEFAULT_FUSION

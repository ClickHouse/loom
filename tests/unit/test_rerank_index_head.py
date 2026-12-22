"""The largest reranker head whose knowledge search keeps its vector leg on the index
path, and the one warning a wider head gets: it is served as set, never clamped."""

from __future__ import annotations

import logging

import pytest

from server.core.vectors.index import domain as vi
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search as ks
from server.knowledge.app import vector_index_read
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.search_legs import fused_rows
from server.settings import settings


def _vector_query(head: int) -> HybridSearchQuery:
    """The vector leg's query of a search with no field but its query, reranked over a
    head of `head`."""
    asked = KnowledgeSearchInput(org="acme", namespace="team", query="lamp wicks")
    return HybridSearchQuery("acme", ("team",), "m", [1.0], fused_rows(ks.page_rows(asked, head)))


def test_the_default_head_reads_the_index_up_to_the_largest_head() -> None:
    """Fails when the head that keeps the index path moves, or the default head of 30
    scans its namespaces instead of reading their index."""
    top = ks.index_head_max()
    assert top == 41
    assert settings.__class__.model_fields["knowledge_search_rerank_top"].default == 30
    assert vector_index_read._request_refusal(_vector_query(30)) == ""
    assert vector_index_read._request_refusal(_vector_query(top)) == ""
    assert vector_index_read._request_refusal(_vector_query(top + 1)) == vi.SKIP_PAGE_SIZE


def test_a_head_past_the_index_path_is_served_as_set_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ks, "_WIDE_HEAD_LOGGED", ks.LogOnce())
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 60)
    with caplog.at_level(logging.WARNING, logger=ks.log.name):
        assert [ks._rerank_pool("fixture") for _ in range(3)] == [60, 60, 60]
        monkeypatch.setattr(settings, "knowledge_search_rerank_top", 30)
        assert ks._rerank_pool("fixture") == 30
        assert ks._rerank_pool("") == 0
    warned = [r.getMessage() for r in caplog.records if "rerank_top" in r.getMessage()]
    assert warned == [
        "knowledge_search_rerank_top 60 asks the vector leg for more candidates than the "
        "index's candidate ceiling allows; the index is skipped for reranked searches"
    ]

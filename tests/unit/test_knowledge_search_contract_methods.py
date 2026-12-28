"""One `knowledge.search` answer whatever method ranks its namespace: the exact scan,
the codes-first scan or the graph.

A defect these fail on: an answer whose keys, types or evidence fields depend on the
method; a method that changes the hits of a fixture all three rank alike; and an answer
that does not name the path in `vector_methods` and `coverage`.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index import methods
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search as handler
from server.knowledge.app import vector_index_read
from tests.unit.test_vector_index_read import (
    _CH,
    MODEL,
    WIDTH,
    _candidate,
    _clean,  # noqa: F401 — the state caches each test starts from
    _hold,
    _scanned,
    _state,
    clock,  # noqa: F401 — the monotonic clock the graph's state is read by
    replicas,  # noqa: F401 — the one replica, which holds the graphs `_state` names
)

# What says which path ranked the leg; every other field is the method's to keep.
_PATH_FIELDS = {"vector_methods", "vector_index_skipped", "coverage"}
_NEAR = [("doc://a", 0.1), ("doc://b", 0.2), ("doc://c", 0.3)]


@pytest.fixture
def answer(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def embed(_text: str) -> list[float]:
        return [0.5] * WIDTH

    async def no_documents(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_marks(*_: Any, **__: Any) -> Any:
        return handler.hit_marks.ServedPage({}, {})

    monkeypatch.setattr(
        handler, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, embed=embed)
    )
    monkeypatch.setattr(handler.hit_documents, "fill", no_documents)
    monkeypatch.setattr(handler.hit_marks, "read", no_marks)

    def run(method: str) -> Any:
        """The answer to one search of `docs` with the namespace on `method`."""
        _hold(_state(method=method))
        ch = _CH(
            candidates=[_candidate(uri, d) for uri, d in _NEAR],
            scan=[_scanned(uri, d) for uri, d in _NEAR],
        )
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        asked = KnowledgeSearchInput(
            org="acme",
            namespace="docs",
            query="deploys",
            namespace_scope="this",
            search_mode="semantic",
            coverage="full",
        )
        out = asyncio.run(handler.handle_knowledge_search(asked))
        vector_index_read.reset_skips()
        return out

    return run


def _shape(value: Any) -> Any:
    """The keys and value types of a dumped answer, without the values."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return type(value).__name__


@pytest.mark.usefixtures("clock")
def test_every_method_answers_the_same_fixture_alike(answer: Any) -> None:
    scan = methods.class_scan("documents")
    outs = {method: answer(method) for method in ("exact", "codes_first", "hnsw")}
    dumped = {
        method: {k: v for k, v in out.model_dump(mode="json").items() if k not in _PATH_FIELDS}
        for method, out in outs.items()
    }

    exact = dumped["exact"]
    assert [hit["source_uri"] for hit in exact["results"]] == [uri for uri, _ in _NEAR]
    for method, fields in dumped.items():
        assert _shape(fields) == _shape(exact), method
        assert fields == exact, method
    assert outs["hnsw"].vector_methods == ["hnsw"]
    assert outs["exact"].vector_methods == outs["codes_first"].vector_methods == ["brute_force"]
    for method, out in outs.items():
        assert out.vector_index_skipped == []
        (leg,) = [leg for leg in out.coverage.legs if leg.vector]
        ranked = {"hnsw": "hnsw", "exact": "exact", "codes_first": scan}[method]
        assert [(v.namespace, v.method, v.skipped) for v in leg.vector] == [("docs", ranked, None)]

"""The graph expansion walks `hops` hops from every seed, and binds every
parameter the hop it sends names.

CH-free: the expansion against a stub client that records which seeds each
hop was asked about.
"""

from __future__ import annotations

import re
from typing import Any

import pytest


class _CH:
    def __init__(self, hops: list[list[dict[str, Any]]]) -> None:
        self.hops = hops
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.calls.append((sql, params or {}))
        if "FROM loom.entity_degree" in sql:
            return []
        return self.hops.pop(0) if self.hops else []


def _hop_count(ch: _CH) -> int:
    return sum(1 for s, _ in ch.calls if "FROM loom.entity_edges" in s)


@pytest.mark.asyncio
async def test_one_hop_by_default_and_hops_walks_further() -> None:
    from server.memory.app.retrieval import fetch_graph_neighbors

    hop1 = [{"neighbor": "acme", "weight": 3, "via_seed": "alice"}]
    hop2 = [{"neighbor": "x", "weight": 1, "via_seed": "acme"}]
    ch = _CH([list(hop1), list(hop2)])
    out = await fetch_graph_neighbors(
        ch, org="o", namespace="n", seed_entities=["alice"], hub_skip_degree=0
    )
    assert out == ["acme"] and _hop_count(ch) == 1
    ch = _CH([list(hop1), list(hop2)])
    paths: dict[str, list[str]] = {}
    out = await fetch_graph_neighbors(
        ch,
        org="o",
        namespace="n",
        seed_entities=["alice"],
        hub_skip_degree=0,
        hops=2,
        paths=paths,
    )
    assert out == ["acme", "x"] and _hop_count(ch) == 2
    hop_queries = [p for s, p in ch.calls if "FROM loom.entity_edges" in s]
    assert hop_queries[1]["seeds"] == ["acme"]
    assert paths["x"] == ["alice", "acme", "x"]


@pytest.mark.asyncio
async def test_an_expansion_at_a_query_date_binds_the_marker_its_support_test_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the expansion at a query date sends, in a namespace whose pairs are
    # tested, a support test that names a parameter the hop does not bind, or reads the
    # stored versions by another prefix than the one an expiry stamps on the version it
    # anonymizes; or when an expansion with no date, or in a namespace whose pairs are
    # not tested, reads the stored versions.
    from server.memory.app import graph_support
    from server.memory.app.retrieval import fetch_graph_neighbors
    from server.memory.domain.expire_reasons import ANONYMIZED_REASON

    async def applies(org: str, namespace: str) -> bool:
        return namespace == "n"

    monkeypatch.setattr(graph_support, "applies", applies)

    async def hop(namespace: str, query_date: str | None) -> tuple[str, dict[str, Any]]:
        ch = _CH([])
        await fetch_graph_neighbors(
            ch,
            org="o",
            namespace=namespace,
            seed_entities=["alice"],
            hub_skip_degree=0,
            query_date=query_date,
        )
        (sent,) = [call for call in ch.calls if "FROM loom.entity_edges" in call[0]]
        return sent

    sql, params = await hop("n", "2024-05-01")
    assert "FROM loom.entity_edge_rows" in sql and "FROM loom.memory_versions" in sql
    assert set(re.findall(r"\{(\w+):", sql)) <= params.keys()
    assert "{anonymized:String}" in sql and params["anonymized"] == ANONYMIZED_REASON
    for namespace, query_date in (("n", None), ("q", "2024-05-01")):
        sql, params = await hop(namespace, query_date)
        assert "loom.memory_versions" not in sql and "anonymized" not in params
        assert set(re.findall(r"\{(\w+):", sql)) <= params.keys()

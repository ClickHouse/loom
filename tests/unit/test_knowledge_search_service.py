"""Unit tests for server/knowledge/app/search.py."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.app import knowledge_search, pg_serving, search_legs
from server.knowledge.app.search import (
    ChunkHit,
    HybridSearchQuery,
    hybrid_search,
    keys_search,
    lexical_search,
)
from server.knowledge.domain.date_range import DateRange


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []


def _row() -> dict[str, Any]:
    return {
        "namespace": "ns",
        "source_uri": "kb://policy.md",
        "chunk_idx": 0,
        "doc_version": 11,
        "content": "Deploy Tue/Thu.",
        "context": "Runbook\nOps > Deploys",
        "tags": ["policy"],
        "chunk_metadata": '{"section_path": ["Ops", "Deploys"], "section_depth": 2}',
        "distance": 0.21,
    }


def _q(**overrides) -> HybridSearchQuery:
    base = {
        "org": "clickhouse",
        "namespaces": ("ns",),
        "embedding_model": "text-embedding-3-small",
        "query_vec": [0.1] * 1536,
        "top_k": 10,
    }
    base.update(overrides)
    return HybridSearchQuery(**base)


@pytest.mark.asyncio
async def test_hybrid_search_emits_canonical_filters() -> None:
    ch = StubCH()
    ch.query_all_returns.append([_row()])
    dated = DateRange(datetime(2024, 3, 1), datetime(2024, 3, 31))
    out = await hybrid_search(_q(dated=dated, tags=["policy"], tags_every=True), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "doc_superseded_at IS NULL" in sql
    assert "embedding_dim > 0" in sql
    assert "embedding_model = {model:String}" in sql
    # Under a date range and the every-tag switch the bare distance is still the one
    # sort key, straight before the limit: the shape that pushes the top-k into the scan.
    assert "dated_at >= {dated_since:DateTime}" in sql
    assert re.search(r"ORDER BY distance ASC\s+LIMIT \{top_k:UInt32\}", sql)
    assert sql.count("ORDER BY") == 1
    assert params["model"] == "text-embedding-3-small"
    assert len(out) == 1 and isinstance(out[0], ChunkHit)
    # Which write inserted the chunk: what the Postgres authority's check reads.
    assert "doc_version," in sql and out[0].doc_version == 11
    assert "context," in sql and out[0].context == "Runbook\nOps > Deploys"


@pytest.mark.asyncio
async def test_tag_filter_applies_hasany() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await hybrid_search(_q(tags=["sec", "policy"]), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "hasAny(tags, {tags:Array(String)})" in sql
    assert params["tags"] == ["sec", "policy"]


@pytest.mark.asyncio
async def test_no_tags_omits_hasany_clause() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await hybrid_search(_q(), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "hasAny(tags" not in sql
    assert "tags" not in params


@pytest.mark.asyncio
async def test_recency_cutoff_filters_ingested_at() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await hybrid_search(_q(since_seconds=3600), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "ingested_at >= {since:DateTime}" in sql
    assert "since" in params


@pytest.mark.asyncio
async def test_hits_hydrate_with_typed_int_chunk_idx() -> None:
    """Defensive: chunk_idx from CH could be UInt32 (cast); hydration
    forces Python int so downstream comparisons don't surprise."""
    ch = StubCH()
    ch.query_all_returns.append([{**_row(), "chunk_idx": 5}])
    out = await hybrid_search(_q(), ch=ch)
    assert isinstance(out[0].chunk_idx, int)
    assert out[0].chunk_idx == 5


@pytest.mark.asyncio
async def test_hits_carry_the_section_breadcrumb_and_tolerate_missing_metadata() -> None:
    ch = StubCH()
    legacy = _row()
    legacy.pop("chunk_metadata")
    ch.query_all_returns.append([_row(), legacy, {**_row(), "chunk_metadata": "not json"}])
    out = await hybrid_search(_q(), ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "chunk_metadata," in sql
    assert out[0].section_path == ("Ops", "Deploys") and out[0].section == "Ops > Deploys"
    assert out[1].section_path == () and out[1].section == ""
    assert out[2].section_path == ()


@pytest.mark.asyncio
async def test_uri_prefix_scope_is_a_startswith_range() -> None:
    """Each prefix becomes startsWith(source_uri, …) over the
    sort-key column; several prefixes are OR-ed; empty strings are dropped."""
    ch = StubCH()
    ch.query_all_returns.append([_row()])
    await hybrid_search(_q(uri_prefixes=["kb://ops/", "", "kb://policy"]), ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "(startsWith(source_uri, {pfx0:String}) OR startsWith(source_uri, {pfx1:String}))" in sql
    assert params["pfx0"] == "kb://ops/" and params["pfx1"] == "kb://policy"
    assert "pfx2" not in params


@pytest.mark.asyncio
async def test_no_uri_prefix_means_no_scope_clause() -> None:
    ch = StubCH()
    ch.query_all_returns.append([_row()])
    await hybrid_search(_q(), ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "startsWith(source_uri" not in sql


@pytest.mark.asyncio
async def test_shared_only_reads_no_user_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read made for the namespace and not for a caller takes only chunks written for
    no one user, on every leg: a passage of a document written for one user would
    otherwise count as one of a shared document."""
    for search in (hybrid_search, lexical_search, keys_search):
        for shared_only in (True, False):
            ch = StubCH()
            query = _q(
                shared_only=shared_only,
                tokens=["refund"],
                idfs=[1.0],
                avgdl=10.0,
                keys=["refund"],
            )
            await search(query, ch=ch)
            asked_sql = [sql for sql, _ in ch.query_all_calls]
            assert asked_sql, search.__name__
            for sql in asked_sql:
                assert ("user_id = '-'" in sql) is shared_only, (search.__name__, shared_only)
    # No operation's wire model can ask for it.
    assert "shared_only" not in knowledge_search.KnowledgeSearchInput.model_fields

    # The namespace's own read asks every leg for shared chunks alone, and keeps the
    # passages that answer the question: a close one, or an exact-key match.
    asked: list[HybridSearchQuery] = []
    close = knowledge_search._close()
    ranked = [
        ChunkHit("ns", "kb://a.md", 0, "close", [], distance=1.0 - close),
        ChunkHit("ns", "kb://b.md", 0, "far", [], distance=1.0 - close + 0.01),
        ChunkHit("ns", "kb://c.md", 0, "key", [], distance=0.9, keys_matched=("refund",)),
        ChunkHit("ns", "kb://d.md", 0, "past the width", [], distance=0.0),
    ]

    class Pools:
        def ranked(self) -> list[ChunkHit]:
            return ranked

    async def collect(query: HybridSearchQuery, mode: str, **kw: Any) -> Pools:
        assert mode == "hybrid"
        asked.append(query)
        return Pools()

    async def served_search(org: str, fetch: Any, k: int) -> tuple[list[Any], int]:
        return await fetch(k), 0

    class Embedder:
        model_name = "fake"

        async def embed(self, text: str) -> list[float]:
            return [0.5]

    monkeypatch.setattr(search_legs, "collect", collect)
    monkeypatch.setattr(pg_serving, "served_search", served_search)
    monkeypatch.setattr(knowledge_search, "get_embedder", Embedder)
    hits = await knowledge_search.shared_passages("o", "ns", "what is the refund window", 3)
    assert [h.content for h in hits] == ["close", "key"]
    (query,) = asked
    assert query.shared_only and (query.org, query.namespaces, query.top_k) == ("o", ("ns",), 3)

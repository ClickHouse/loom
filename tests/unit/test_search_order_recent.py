"""`order: "recent"` on knowledge.search without a ClickHouse server: what it serves
otherwise than sent and what it refuses, that it embeds nothing and reads no statistics,
the columns its order statement names, the keyed read that fetches the hit columns, the
head check before the one-per-document cut, the mirrored pass, and what the statement
keeps when it runs on clickhouse-local against the real `loom.chunks`.
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.fanout import Fanout
from server.core import errors
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import knowledge_search as ks
from server.knowledge.app import pg_serving, source_ranking, source_search
from server.knowledge.app import search as search_app
from server.knowledge.app.search import ChunkHit, HybridSearchQuery, recent_page
from server.knowledge.app.source_access import Admitted
from server.knowledge.app.source_search import Hydrated
from server.knowledge.domain import search_order
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.search_order import LISTING_FILTERS
from server.knowledge.store import source_candidates
from server.memory.api.models_loom_search import SearchInput
from server.memory.app import rerank as rerank_mod
from server.memory.app.loom_search import plan as loom_plan
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.fusion_fake import DEFAULT_FUSION

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
ORDER = "ORDER BY dated_at DESC, namespace DESC, source_uri DESC, doc_version DESC, chunk_idx ASC"
# The order statement's one-row-per-version cut, to its line end: the read of answered
# documents cuts by the revision too.
CUT = "LIMIT 1 BY namespace, source_uri, doc_version\n"
MIRROR = "acl-" + "1" * 24  # the namespace that holds a mirrored source's copies
SID = "11111111-1111-4111-8111-111111111111"


def _input(**fields: Any) -> KnowledgeSearchInput:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "query": "harbour pilot",
        "search_mode": "lexical",
        "order": "recent",
        "namespaces": ["n"],
    }
    return KnowledgeSearchInput(**{**base, **fields})


def _at(day: int) -> str:
    """A `dated_at` as the driver's JSON and a keyed row both carry it."""
    return f"2024-03-{day:02d} 09:00:00"


def _page_row(
    uri: str, day: int, *, version: int = 1, idx: int = 0, ns: str = "n"
) -> dict[str, Any]:
    """One row of the order statement's answer; the revision is the version's."""
    return {
        "namespace": ns,
        "source_uri": uri,
        "chunk_idx": idx,
        "doc_version": version,
        "revision": version,
        "dated_at": _at(day),
    }


def _keyed(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The keyed read's answer: the hit columns of each key asked for."""
    return [
        {
            "namespace": ns,
            "source_uri": uri,
            "chunk_idx": idx,
            "doc_version": version,
            "revision": revision,
            "content": f"harbour text of {uri} v{version}",
            "context": uri,
            "tags": [],
            "chunk_metadata": json.dumps({"revision": revision}),
            "ingested_at": None,
            "agent": "-",
            "session_id": "-",
            "source_class": "asserted",
        }
        for ns, uri, idx, version, revision in params["keys"]
    ]


class _Embedder:
    model_name = MODEL

    async def embed(self, text: str) -> list[float]:
        raise AssertionError("a search ordered by date embedded its query")


def _world(monkeypatch: pytest.MonkeyPatch, page: list[dict[str, Any]]) -> RecordingCH:
    """The handler over a recording ClickHouse whose order statement answers `page`,
    cut to the statement's own `page_k`, with an embedder and corpus statistics that
    fail the test when read."""

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return list(dict.fromkeys([namespace, *names]))

    async def no_stats(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a search ordered by date read BM25 statistics")

    ch = RecordingCH(strict=False)
    ch.on(CUT, lambda _sql, params: page[: params["page_k"]])
    ch.on("IN {keys:Array(Tuple(String, String, UInt32, UInt64, UInt64))}", _keyed)
    ch.install(monkeypatch)
    monkeypatch.setattr(search_app, "_default_client", lambda: ch)
    monkeypatch.setattr(ks, "get_embedder", _Embedder)
    monkeypatch.setattr(ks, "readable_namespaces", named)
    monkeypatch.setattr(knowledge_bm25, "lexical_stats", no_stats)
    monkeypatch.setattr(ks.gaps_app, "record_miss", lambda **_k: None)
    return ch


@pytest.mark.parametrize("mode", ["hybrid", "semantic"])
async def test_recent_with_a_vector_leg_is_served_by_words_and_says_so(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when a mode with a vector leg is refused, embeds the query (`_Embedder`
    raises), is served by relevance, or the answer does not name the mode it served."""
    _world(monkeypatch, [_page_row("new", 9), _page_row("old", 3)])
    out = await ks.handle_knowledge_search(_input(search_mode=mode))
    assert [h.source_uri for h in out.results] == ["new", "old"]
    assert [a.model_dump(exclude_none=True) for a in out.applied] == [
        {"field": "search_mode", "requested": mode, "served": "lexical", "reason": "order_recent"}
    ]


async def test_a_reranker_and_span_narrowing_are_served_off_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a named reranker or `narrow_spans` is refused or applied to a page in
    date order, or `applied` does not name what was served instead."""

    async def no_rerank(**_k: Any) -> Any:
        raise AssertionError("a search ordered by date called a reranker")

    monkeypatch.setattr(rerank_mod, "rerank_outcome", no_rerank)
    _world(monkeypatch, [_page_row("new", 9), _page_row("old", 3)])
    out = await ks.handle_knowledge_search(
        _input(rerank="builtin:cohere", narrow_spans=True, coverage="full")
    )
    assert [h.source_uri for h in out.results] == ["new", "old"]
    assert all(h.span == "" for h in out.results)
    assert [(a.field, a.requested, a.served, a.reason) for a in out.applied] == [
        ("rerank", "builtin:cohere", "none", "order_recent"),
        ("narrow_spans", True, False, "order_recent"),
    ]
    assert out.reranked_by == ""
    assert out.coverage is not None
    [leg] = out.coverage.legs
    assert leg.rerank is not None
    assert (leg.rerank.endpoint, leg.rerank.state, leg.rerank.reason) == (
        "builtin:cohere",
        "skipped",
        "order_recent",
    )


async def test_an_empty_rerank_and_the_default_narrow_spans_are_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that names no reranker is served, and the deployment's default
    reranker does not reorder its page: fails when the default `rerank` or
    `narrow_spans` is refused, or the default reranker runs."""

    async def no_rerank(**_k: Any) -> Any:
        raise AssertionError("a search ordered by date called a reranker")

    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:openai")
    monkeypatch.setattr(rerank_mod, "rerank_outcome", no_rerank)
    _world(monkeypatch, [_page_row("old", 3), _page_row("new", 9)][::-1])
    for fields in ({}, {"rerank": ""}, {"rerank": "none"}, {"narrow_spans": False}):
        out = await ks.handle_knowledge_search(_input(coverage="full", **fields))
        assert [h.source_uri for h in out.results] == ["new", "old"]
        assert out.reranked_by == "" and out.applied == []
        # The deployment's default would have reranked: the leg says it was skipped.
        assert out.coverage is not None
        rerank = out.coverage.legs[0].rerank
        if fields.get("rerank") == "none":
            assert rerank is None
        else:
            assert rerank is not None and (rerank.state, rerank.reason) == (
                "skipped",
                "order_recent",
            )


async def test_recent_embeds_nothing_and_reads_no_statistics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One order statement over every namespace of the fan-out, no vector in it or its
    parameters, and a page three times `top_k`: fails when the query is embedded, the
    BM25 statistics are read (`_world` raises on both), the namespaces are read in a
    private pass and a public one, or a hit carries a score."""

    async def fan_out(org: str, *_a: Any, **_k: Any) -> Fanout:
        return Fanout(org=org, namespaces=("n", "m"), cap=8)

    async def no_visibility(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a search ordered by date split its namespaces into two passes")

    page = [_page_row("b", 9, ns="m"), _page_row("a", 5), _page_row("c", 2, ns="m")]
    ch = _world(monkeypatch, page)
    monkeypatch.setattr(ks.fanout, "resolve_fanout", fan_out)
    monkeypatch.setattr(ks.namespace_visibility, "visibility_map", no_visibility)
    out = await ks.handle_knowledge_search(_input(namespaces=[], top_k=4))

    [order] = ch.statements(CUT)
    assert order.params["nss"] == ["n", "m"] and order.params["page_k"] == 12
    assert order.params["toks"] == ["harbour", "pilot"]
    assert "q" not in order.params and "idfs" not in order.params
    assert not any("cosineDistance" in s.sql for s in ch.statements())
    # The page crosses namespaces in date order, and no hit is scored.
    assert [(h.namespace, h.source_uri) for h in out.results] == [
        ("m", "b"),
        ("n", "a"),
        ("m", "c"),
    ]
    for hit in out.results:
        assert (hit.score, hit.lexical_score, hit.similarity, hit.distance) == (0, 0, 0, 1)
    assert out.embedding_model == MODEL


async def test_an_unscored_page_records_no_similarity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hit ordered by date marks itself `knowledge_recent`, so the retrieval-quality
    recorder, which reads a `knowledge` hit's distance as a cosine, records the page's
    hits and no top similarity: fails when the page is recorded as a search whose best
    hit has similarity 0."""
    from server.observability import metrics
    from server.observability import otel as _otel

    _world(monkeypatch, [_page_row("b", 9), _page_row("a", 5)])
    out = await ks.handle_knowledge_search(_input())
    assert [h.source for h in out.results] == ["knowledge_recent", "knowledge_recent"]
    spans: list[dict[str, Any]] = []
    monkeypatch.setattr(_otel, "set_search_attributes", lambda **kw: spans.append(kw))
    metrics.record_search_quality("knowledge.search", namespace="n", result=out.model_dump())
    assert [(s["hits"], s["top_similarity"]) for s in spans] == [(2, None)]
    # The same page marked as scored hits would read as a search that found nothing close.
    scored = {"results": [{**h.model_dump(), "source": "knowledge"} for h in out.results]}
    metrics.record_search_quality("knowledge.search", namespace="n", result=scored)
    assert spans[-1]["top_similarity"] == 0.0


async def test_one_hit_per_document_newest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two live versions of document `a` are in the statement's answer. Under the
    ClickHouse authority the newer one answers, once. Under the Postgres authority the
    head serves only the older one: it answers, once, at its own date, and the search
    fetches once more, twice as deep. Fails when a document answers twice, when the
    version the head does not serve wins, or when the cut runs before the head check
    and the document disappears."""
    page = [
        _page_row("a", 20, version=3),
        _page_row("b", 15),
        _page_row("a", 10, version=2, idx=1),
    ]
    ch = _world(monkeypatch, page)
    out = await ks.handle_knowledge_search(_input(top_k=1))
    assert [(h.source_uri, h.revision) for h in out.results] == [("a", 3)]
    out = await ks.handle_knowledge_search(_input(top_k=5))
    assert [(h.source_uri, h.revision) for h in out.results] == [("a", 3), ("b", 1)]
    assert out.stale_dropped == 0

    async def stale(org: str, chunks: list[Any]) -> list[bool]:
        return [c.source_uri == "a" and c.doc_version == 3 for c in chunks]

    monkeypatch.setattr(pg_serving.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_serving, "stale", stale)
    ch.calls.clear()
    out = await ks.handle_knowledge_search(_input(top_k=1))
    assert [(h.source_uri, h.revision) for h in out.results] == [("b", 1)]
    # A full page lost a row to the head check, so the next one is twice as deep.
    assert [s.params["page_k"] for s in ch.statements(CUT)] == [3, 6]
    out = await ks.handle_knowledge_search(_input(top_k=5))
    assert [(h.source_uri, h.revision, h.chunk_idx) for h in out.results] == [
        ("b", 1, 0),
        ("a", 2, 1),
    ]
    assert out.stale_dropped == 1


def _q(**overrides: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("ns",),
        "embedding_model": MODEL,
        "query_vec": [],
        "top_k": 15,
        "tokens": ["harbour"],
        "recent": True,
    }
    return HybridSearchQuery(**{**base, **overrides})


async def test_the_order_statement_reads_no_wide_column() -> None:
    """Under every filter a search can carry, the statement names neither the vector,
    nor `content`, nor `context`, nor a codes setting, and ClickHouse orders, cuts and
    limits the page: fails when the statement names `embedding`, a code column or
    `content`, or leaves the order or the limit to the caller."""
    at = datetime(2024, 3, 1)
    ch = RecordingCH().on(CUT, [])
    q = _q(
        query_vec=[0.5] * 8,
        tags=["a", "b"],
        tags_every=True,
        since_seconds=60,
        dated=DateRange(at, at),
        uri_prefixes=["docs/"],
        session_ids=["s"],
        source_classes=["asserted"],
        formats=["markdown"],
        block_types=["paragraph"],
        shared_only=True,
    )
    assert (await recent_page(q, ch=ch)).hits == []
    [order] = ch.calls
    names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", order.sql))
    assert not names & {"embedding", "content", "context", "cosineDistance", "keys"}
    assert not any("codes" in name or "vector" in name for name in names)
    assert {"content_lc", "context_lc", "dated_at"} <= names
    assert re.search(
        rf"PREWHERE .*hasAnyTokens\(content_lc.*hasAnyTokens\(context_lc.*\s+WHERE .*\s+"
        rf"{re.escape(ORDER)}\s+{re.escape(CUT)}\s+LIMIT \{{page_k:UInt32\}}\s+"
        r"SETTINGS query_plan_direct_read_from_text_index = 0\s*$",
        order.sql,
        re.DOTALL,
    )
    # The request's filters are the statement's, and no vector is sent.
    assert "dated_at >= {dated_since:DateTime}" in order.sql
    assert "hasAll(tags, {tags:Array(String)})" in order.sql
    assert order.params["page_k"] == 15 and order.params["toks"] == ["harbour"]
    assert "q" not in order.params and "top_k" not in order.params


async def test_the_fetch_runs_through_source_candidates_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hit columns of a page of seventy come from the keyed read in batches of 64
    and 6, at the page's exact keys and under the request's query tag; a page row the
    keyed read does not return is dropped. Fails when the content comes from another
    statement, a batch passes the bound, or another version stands in for a row retired
    between the two reads."""
    page = [_page_row(f"doc-{n:02d}", 28 - n % 27, version=7) for n in range(70)]
    gone = ("ns", "doc-03", 0, 7, 7)
    asked: list[tuple[str, str, list[Any], bool]] = []
    real = source_candidates.chunks

    async def chunks(org: str, model: str, keys: list[Any], **kw: Any) -> list[dict[str, Any]]:
        asked.append((org, model, list(keys), kw["mirrored"]))
        return await real(org, model, [k for k in keys if k != gone], **kw)

    monkeypatch.setattr(source_candidates, "chunks", chunks)
    ch = RecordingCH()
    ch.on(CUT, [{**row, "namespace": "ns"} for row in page])
    ch.on("IN {keys:Array(Tuple(String, String, UInt32, UInt64, UInt64))}", _keyed)
    hits = (await recent_page(_q(top_k=70), ch=ch)).hits

    assert [(org, model, len(keys), mirrored) for org, model, keys, mirrored in asked] == [
        ("o", MODEL, 64, False),
        ("o", MODEL, 6, False),
    ]
    keys = [key for _org, _model, batch, _m in asked for key in batch]
    assert keys == [("ns", row["source_uri"], 0, 7, 7) for row in page]
    # Statement order is kept, each hit carries its own key's columns, and the retired
    # row is absent.
    assert [h.source_uri for h in hits] == [
        row["source_uri"] for row in page if row["source_uri"] != "doc-03"
    ]
    assert all(h.content == f"harbour text of {h.source_uri} v7" for h in hits)
    assert all((h.doc_version, h.revision, h.distance, h.score) == (7, 7, 1.0, 0.0) for h in hits)
    assert hits[0].dated_at == datetime(2024, 3, 28, 9)


async def test_recent_without_a_token_or_a_filter_points_to_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A query with no word (no run of letters or digits) and no filter is refused, not
    answered with an empty page that reads as "no document": the message and `detail`
    name what to send instead."""
    ch = _world(monkeypatch, [])
    for query in ("", "? !", "- / -"):
        with pytest.raises(errors.OrderRecentNeedsAWordError) as refused:
            await ks.handle_knowledge_search(_input(query=query))
        assert refused.value.code == "ORDER_RECENT_NEEDS_A_WORD"
        assert refused.value.status_code == 422
        assert refused.value.message.startswith("Put a word in the query")
        assert "knowledge.list" in refused.value.message
        detail = refused.value.to_detail()
        assert detail["list_op"] == "knowledge.list"
        assert detail["admits"] == list(LISTING_FILTERS)
    assert ch.calls == []


@pytest.mark.parametrize(
    ("query", "words"), [("UI", ["ui"]), ("a", ["a"]), ("UI design", ["design"])]
)
async def test_a_short_word_is_matched_when_the_query_holds_no_longer_one(
    monkeypatch: pytest.MonkeyPatch, query: str, words: list[str]
) -> None:
    """Fails when a query whose words are all shorter than the lexical leg's is refused as
    one with no word, or read as a listing, or when its short words are matched beside a
    longer one the lexical leg matches alone."""
    ch = _world(monkeypatch, [_page_row("ui-guide", 9)])
    out = await ks.handle_knowledge_search(_input(query=query))
    assert [h.source_uri for h in out.results] == ["ui-guide"]
    [order] = ch.statements(CUT)
    assert order.params["toks"] == words
    assert "hasAnyTokens(content_lc, {toks:Array(String)})" in order.sql


async def test_a_listing_with_a_filter_reads_every_document_it_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search ordered by date with no word but a filter is refused, or its
    order statement asks for a text term instead of listing every chunk the filter
    keeps."""
    ch = _world(monkeypatch, [_page_row("new", 9), _page_row("old", 3)])
    out = await ks.handle_knowledge_search(_input(query="", uri_prefix=["docs/"]))
    assert [h.source_uri for h in out.results] == ["new", "old"]
    [order] = ch.statements(CUT)
    prewhere = order.sql.split("PREWHERE", 1)[1].split("WHERE", 1)[0]
    assert prewhere.strip() == "1" and "toks" not in order.params
    # Nothing but the filter matched: each hit says so, unscored.
    assert [h.matched_by for h in out.results] == [["filter"], ["filter"]]
    worded = await ks.handle_knowledge_search(_input(uri_prefix=["docs/"]))
    assert [h.matched_by for h in worded.results] == [["words"], ["words"]]


# The order both search ops follow: (query, contains, a listing filter sent, the order
# sent) -> `search.query`'s order with the reason its `applied` names, and
# `knowledge.search`'s order.
REFUSED = "refused"
ORDER_TABLE = [
    ("harbour", None, False, None, ("relevance", None), "relevance"),
    ("harbour", None, True, "relevance", ("relevance", None), "relevance"),
    ("harbour", None, True, "recent", ("recent", None), "recent"),
    ("", "ERR_42", False, None, ("recent", "no_query"), "relevance"),
    ("", "ERR_42", False, "recent", ("recent", None), "recent"),
    ("", None, True, None, ("recent", "no_query"), "relevance"),
    ("", None, True, "relevance", ("recent", "no_query"), "relevance"),
    ("", None, True, "recent", ("recent", None), "recent"),
    ("", None, False, None, REFUSED, "relevance"),
    ("", None, False, "relevance", REFUSED, "relevance"),
    ("", None, False, "recent", REFUSED, REFUSED),
]


@pytest.mark.parametrize(
    ("query", "contains", "filtered", "sent", "unified", "document"), ORDER_TABLE
)
async def test_both_search_ops_follow_the_order_table(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    contains: str | None,
    filtered: bool,
    sent: str | None,
    unified: Any,
    document: str,
) -> None:
    """`search.query` lists a query with no word newest first under `contains` or a
    listing filter, naming the order unless it was sent recent, and refuses one with
    neither; `knowledge.search` ranks an empty query by relevance unless sent `recent`,
    lists only then, and refuses only then. Fails when either op serves another order,
    names it otherwise or refuses otherwise."""
    _world(monkeypatch, [])
    fields: dict[str, Any] = {"uri_prefix": ["docs/"]} if filtered else {}
    if contains is not None:
        fields["contains"] = contains
    unified_input = SearchInput(org="o", namespace="n", query=query, order=sent, **fields)
    if unified == REFUSED:
        with pytest.raises(errors.OrderRecentNeedsAWordError):
            loom_plan.served_order(unified_input)
    else:
        order, applied = loom_plan.served_order(unified_input)
        assert (order, applied.reason if applied else None) == unified
        assert applied is None or applied.requested == sent
    document_input = _input(query=query, search_mode="hybrid", order=sent or "relevance", **fields)
    if document == REFUSED:
        with pytest.raises(errors.OrderRecentNeedsAWordError):
            await ks.resolve_search(document_input)
        return
    request = await ks.resolve_search(document_input)
    assert request.input.order == document
    words = knowledge_bm25.tokenize(query)
    listed = ks.scoped_query(
        request.input, request.namespaces, model=MODEL, query_vec=[], top_k=5, words=words
    ).list_all
    assert listed == (document == "recent" and not words and contains is None)


# One value of each listing filter, each enough alone to list by.
LISTING_ALONE: dict[str, Any] = {
    "contains": "ERR_42",
    "sources": ["team-wiki"],
    "kinds": ["wiki"],
    "uri_prefix": ["docs/"],
    "tags": ["team:payments"],
    "since": "2026-11-01T00:00:00Z",
    "until": "2026-12-01T00:00:00Z",
    "facets": {"state": "closed"},
    "linked_to": {"address": "https://tracker.example.com/acme/7"},
    "not_linked": {"relations": ["fixes"], "direction": "in"},
}
# Fields that narrow, count or shape a search but name no document to list.
NO_LISTING: dict[str, Any] = {
    "tags_every": True,
    "facet_counts": ["component"],
    "facets": {},
    "namespaces": ["team-x"],
    "sections": ["knowledge"],
    "lifecycle": "exclude_archived",
    "source_classes": ["asserted"],
    "formats": ["markdown"],
    "block_types": ["heading"],
    "session_ids": ["s-1"],
    "date": "created",
}


def test_each_listing_filter_alone_lists_newest_first() -> None:
    """Every listing filter, the facet and link filters among them, lets a query with no
    word list on `search.query` (named in `applied`) and on a `knowledge.search` ordered
    by date. Fails when one is refused, or a filter is added to `LISTING_FILTERS` with no
    case here."""
    assert set(LISTING_ALONE) == set(LISTING_FILTERS)
    for name, value in LISTING_ALONE.items():
        order, applied = loom_plan.served_order(
            SearchInput(org="o", namespace="n", query="", **{name: value})
        )
        assert order == "recent" and applied is not None, name
        assert (applied.field, applied.reason) == ("order", "no_query"), name
        filters = search_order.listing_filters(_input(query="", **{name: value}))
        assert filters == (name,), name
        search_order.check_recent(tokens=[], filters=filters)


def test_a_field_that_names_no_listing_is_refused_alone() -> None:
    """`facet_counts` counts, an empty `facets` filters nothing, and `namespaces`,
    `sections`, `lifecycle`, `tags_every` and the document filters narrow what another
    filter names: alone, each is refused on both ops, naming `knowledge.list` and the
    filters that list, the facet and link filters among them. Fails when one of them
    lists the whole corpus."""
    for name, value in NO_LISTING.items():
        unified = SearchInput(org="o", namespace="n", query="", **{name: value})
        with pytest.raises(errors.OrderRecentNeedsAWordError) as refused:
            loom_plan.served_order(unified)
        detail = refused.value.to_detail()
        assert detail["list_op"] == "knowledge.list", name
        assert {"facets", "linked_to", "not_linked"} <= set(detail["admits"]), name
        for named in (*LISTING_FILTERS, "knowledge.list"):
            assert named in refused.value.message, (name, named)
        if name in KnowledgeSearchInput.model_fields:
            filters = search_order.listing_filters(_input(query="", **{name: value}))
            with pytest.raises(errors.OrderRecentNeedsAWordError):
                search_order.check_recent(tokens=[], filters=filters)


async def test_facet_counts_of_a_listing_read_the_whole_filter_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing's facet counts read one query over its filters, the source filter's
    tags among them, whatever its page and `top_k`, and the answer says they cover the
    filters. A source filter that selects nothing reads nothing, the declared fields
    included: each asked field counts empty, and a field its namespaces' sources declare
    is not refused for the namespaces the filter left. Fails when the counts read the
    page or the ranked hits, leave the source filter out, count a corpus the search did
    not read, or refuse a search that selects nothing as naming an undeclared field."""
    from server.knowledge.api.models_facets import FacetFieldCounts
    from server.knowledge.app import facet_reads, source_filter
    from server.knowledge.app.source_filter import SourceSelection

    ch = _world(monkeypatch, [_page_row("new", 9), _page_row("old", 3)])
    counted: list[HybridSearchQuery] = []
    declared_in: list[list[str]] = []
    one = FacetFieldCounts(values=[], other_count=0, distinct_values=1, missing=0)

    async def counts(q: HybridSearchQuery, ask: Any, plan: Any) -> Any:
        counted.append(q)
        return {field: one for field in ask.count_fields}, None

    async def declared(org: str, namespaces: Any) -> dict[str, frozenset[str]]:
        # As the read answers: the fields of the sources registered in `namespaces`.
        declared_in.append(list(namespaces))
        keyword = frozenset({"keyword"})
        return {"component": keyword, "state": keyword} if namespaces else {}

    selection = SourceSelection((), ("source:team-wiki",), frozenset({"n"}))

    async def selected(*_a: Any, **_k: Any) -> SourceSelection:
        return selection

    monkeypatch.setattr(facet_reads, "counts", counts)
    monkeypatch.setattr(facet_reads, "declared", declared)
    monkeypatch.setattr(source_filter, "resolve", selected)
    for top_k in (1, 50):
        out = await ks.handle_knowledge_search(
            _input(query="", sources=["team-wiki"], facet_counts=["component"], top_k=top_k)
        )
        assert out.facet_counts == {"component": one}
        assert out.coverage is not None and out.coverage.facet_counts_scope == "filters"
    assert [(q.source_tags, q.top_k, q.query_vec) for q in counted] == [
        (("source:team-wiki",), 1, []),
        (("source:team-wiki",), 1, []),
    ]
    assert declared_in == [["n"], ["n"]]
    counted.clear()
    declared_in.clear()
    selection = SourceSelection((), (), frozenset())
    ch.calls.clear()
    out = await ks.handle_knowledge_search(
        _input(
            query="",
            sources=["team-wiki"],
            facets={"state": "closed"},
            facet_counts=["component", "state"],
        )
    )
    assert counted == [] and declared_in == [] and ch.statements(CUT) == []
    empty = FacetFieldCounts(values=[], other_count=0, distinct_values=0, missing=0)
    assert out.results == [] and out.facet_counts == {"component": empty, "state": empty}


def test_a_cursor_holds_to_the_facets_it_was_cut_for() -> None:
    """A cursor's digest holds `facets` when the request sends them: other facets give
    another digest, the order of the fields and of a set's values none, and unset or
    empty facets the digest of a request without them, which a build that reads no
    facets computes too. Fails when a later page continues under other facets, or a
    cursor of a search without facets no longer reads across builds."""

    def digest(**fields: Any) -> str:
        return ks._cursor_digest(_input(**fields))

    closed = digest(facets={"state": "closed", "component": ["api", "web"]})
    assert closed == digest(facets={"component": ["web", "api"], "state": "closed"})
    others = {
        digest(facets={"state": "open", "component": ["api", "web"]}),
        digest(facets={"state": "closed"}),
        digest(),
    }
    assert closed not in others and len(others) == 3
    # A listing, with no word in its query, binds them alike.
    assert digest(query="", facets={"state": "closed"}) != digest(query="")
    assert digest(facets={}) == digest() == digest(facets=None)


def _copy(uri: str, day: int, *, original: str = "docs") -> Hydrated:
    """A mirrored candidate of the `recent` leg and its keyed row, stored in the mirror
    namespace and served under `original`."""
    candidate = {
        **_page_row(f"{uri}#{SID}", day, ns=MIRROR),
        "distance": 1.0,
        "lexical": 0.0,
        "matched": [],
    }
    return Hydrated(
        Admitted(original, candidate, {"version": 1, "title": uri}),
        {"content": f"copy of {uri}", "chunk_metadata": json.dumps({"revision": 1})},
    )


async def test_the_mirrored_pass_orders_the_same_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """The statement the pass over a mirrored source's copies opens has the ordinary
    statement's order and one-per-version cut and reads no vector, and ordinary and
    mirrored hits join in that order under the address each is served at. Fails when
    the mirrored statement ranks by BM25 or by distance, or a copy is placed by the
    mirror's namespace instead of by its date."""
    opened: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def candidates(sql: str, params: dict[str, Any]) -> Any:
        opened.append((sql, params))

        async def rows() -> Any:
            for row in ():
                yield row

        yield rows()

    monkeypatch.setattr(source_search.store, "candidates", candidates)
    monkeypatch.setattr(source_search.pg, "enabled", lambda: False)
    plan: Any = SimpleNamespace(
        org="o",
        discovery_sources={(MIRROR, SID): "ns"},
        discovery_reader=None,
        discovery_keys=lambda: ["anyone"],
        failed=False,
        unread=False,
        check=AsyncMock(return_value=[]),
    )
    assert await source_search.collect_leg(plan, _q(query_vec=[0.5] * 8), "recent", limit=5) == []
    assert not plan.failed
    [(sql, bound)] = opened
    ordinary = RecordingCH().on(CUT, [])
    await recent_page(_q(), ch=ordinary)
    for statement in (sql, ordinary.calls[0].sql):
        assert ORDER in statement and CUT in statement
        assert "cosineDistance" not in statement and "bm25" not in statement.lower()
    # A stream the admission check ends: no page limit, and no vector bound.
    assert "LIMIT {page_k:UInt32}" not in sql and sql.rstrip().endswith("FORMAT JSONEachRow")
    assert bound["nss"] == [MIRROR] and bound["toks"] == ["harbour"] and "q" not in bound
    assert "hasAny(access_keys, {acl_keys:Array(String)})" in sql

    def hit(uri: str, day: int) -> ChunkHit:
        return ChunkHit("docs", uri, 0, uri, [], 1.0, dated_at=datetime(2024, 3, day, 9))

    pool = [hit("wharf", 20), hit("quay", 8)]
    ranked = source_ranking.rank(
        {"recent": pool},
        {"recent": [_copy("drive:pier", 14), _copy("drive:dock", 2), _copy("wharf", 25)]},
        legs=("recent",),
        fallback=pool,
        top_k=3,
        fusion=DEFAULT_FUSION,
    )
    # The copy of `wharf` is shadowed by the ordinary document at that address.
    assert [(r.chunk.namespace, r.chunk.source_uri, r.mirrored) for r in ranked] == [
        ("docs", "wharf", False),
        ("docs", "drive:pier", True),
        ("docs", "quay", False),
    ]
    assert ranked[1].chunk.dated_at == datetime(2024, 3, 14, 9)
    assert (ranked[1].chunk.score, ranked[1].chunk.distance) == (0.0, 1.0)


def _chunk(
    uri: str,
    day: int | None,
    *,
    idx: int = 0,
    version: int = 1,
    content: str = "The harbour pilot boards at the buoy.",
    context: str = "runbook",
    namespace: str = "ns",
) -> str:
    """One embedded chunk of `uri` at `version`, its document dated `day` of March 2024
    by its source (None: no source date, written in 2021)."""
    metadata = "{}" if day is None else f'{{"source_modified_at": "2024-03-{day:02d}T09:00:00Z"}}'
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "doc_version, embedding_model, embedding_dim, embedding, doc_metadata, chunk_metadata, "
        f"ingested_at) VALUES ('o', '{namespace}', '{uri}', {idx}, '{content}', '{context}', "
        f"{version}, '{MODEL}', 3072, arrayWithConstant(3072, toBFloat16(0.1)), '{metadata}', "
        f"'{{\"revision\": {version}}}', '2021-06-01 00:00:00')"
    )


@needs_clickhouse
def test_the_statement_orders_cuts_and_limits_on_the_real_table() -> None:
    """The leg run on clickhouse-local: newest document first, an undated document by
    its write time, one row per live version (its first matching chunk), a retired
    version and another namespace's document left out, a match in the context alone
    kept, a chunk with no text or without the word left out, and the page cut after
    the order. Fails when the order, the cut or the limit is not the statement's."""
    retire = (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version) VALUES ('o', 'ns', '{MODEL}', 'replaced', 1)"
    )
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("old", 2),
        _chunk("newest", 28, idx=0, content="Tide tables for the estuary."),
        _chunk("newest", 28, idx=1),
        _chunk("newest", 28, idx=2),
        _chunk("replaced", 30, version=1),
        _chunk("replaced", 12, version=2),
        retire,
        _chunk("twice-live", 20, version=1),
        _chunk("twice-live", 21, version=2),
        _chunk("undated", None),
        _chunk("context-only", 9, content="Tide tables for the estuary.", context="harbour notes"),
        _chunk("no-text", 29, content="", context="harbour notes"),
        _chunk("off-topic", 27, content="The keeper trims the lamp."),
        _chunk("elsewhere", 31, namespace="other"),
    ]
    hits = asyncio.run(recent_page(_q(top_k=20), ch=LocalCH(*setup))).hits
    assert [(h.source_uri, h.doc_version, h.chunk_idx) for h in hits] == [
        ("newest", 1, 1),
        ("twice-live", 2, 0),
        ("twice-live", 1, 0),
        ("replaced", 2, 0),
        ("context-only", 1, 0),
        ("old", 1, 0),
        ("undated", 1, 0),
    ]
    assert hits[0].dated_at == datetime(2024, 3, 28, 9) and "harbour" in hits[0].content
    assert hits[-1].dated_at == datetime(2021, 6, 1)
    # The limit applies after the order and the cut: the two newest documents.
    page = asyncio.run(recent_page(_q(top_k=2), ch=LocalCH(*setup))).hits
    assert [(h.source_uri, h.doc_version) for h in page] == [("newest", 1), ("twice-live", 2)]

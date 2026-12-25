"""The citation prior on the two searches: a prior of 0 reads nothing and serves the very
hits, a credited hit moves and gains the match reason last, a placed hit keeps its slot,
an unread credit store and one that answers past the search's deadline keep the order with
a note, the dumped hits of `search.query` move as the models of `knowledge.search` do, and
each op refuses the prior where it reads no credit."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.errors import PastTimeUnsupportedError
from server.knowledge.api.models_anchors import ReplacedByOut
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import citation_prior, knowledge_search, past_time, source_access
from server.knowledge.store import citation_credits as credits_store
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import fanout, handler
from server.observability import degradations
from server.settings import settings
from tests.unit._search_plan import NO_DEADLINE, search_plan

ORG, NS = "acme", "kb"
AT = "2020-01-01T00:00:00Z"  # a past instant: a time field may not name the future


def _hit(uri: str, score: float, *matched: str, chunk: int = 0, **over: Any) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=chunk,
        content=f"text of {uri}",
        tags=[],
        distance=0.1,
        similarity=0.9,
        namespace=NS,
        matched_by=list(matched or ("words", "meaning")),
        score=score,
        **over,
    )


def _lowered(hit: _SearchHit) -> _SearchHit:
    hit._lowered_by = ""  # an open mark on the document ranks it lower
    return hit


class _Credits:
    """`credit_counts` answering `counts` after `delay_s` seconds, recording each read."""

    def __init__(self, counts: dict[str, int] | BaseException, delay_s: float = 0.0) -> None:
        self.counts, self.delay_s, self.reads = counts, delay_s, []

    async def __call__(
        self, org: str, items: Sequence[tuple[str, str, str]], *, days: int, **_: Any
    ) -> dict[tuple[str, str, str], int]:
        self.reads.append((org, list(items), days))
        await asyncio.sleep(self.delay_s)
        if isinstance(self.counts, BaseException):
            raise self.counts
        return {("document", NS, uri): n for uri, n in self.counts.items()}


@pytest.fixture
def credits(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(counts: dict[str, int] | BaseException, delay_s: float = 0.0) -> _Credits:
        read = _Credits(counts, delay_s)
        monkeypatch.setattr(credits_store, "credit_counts", read)
        return read

    return install


async def test_a_prior_of_zero_reads_nothing_and_serves_the_very_hits(credits: Any) -> None:
    read = credits(AssertionError("a prior of 0 reads no credit"))
    hits = [_hit("a", 0.5), _hit("b", 0.4)]
    dumped = [h.model_dump() for h in hits]
    assert await citation_prior.apply_to_models(ORG, hits, 0.0) is hits
    assert await citation_prior.apply_to_dicts(ORG, dumped, 0.0) is dumped
    assert await citation_prior.apply_to_models(ORG, [], 0.5) == []
    assert read.reads == []


async def test_a_credited_hit_moves_and_gains_the_reason_last(credits: Any) -> None:
    read = credits({"b": 2})
    a, b, b2 = _hit("a", 0.6, "words"), _hit("b", 0.6), _hit("b", 0.3, chunk=1)
    out = await citation_prior.apply_to_models(ORG, [a, b, b2], 0.5)
    assert [(h.source_uri, h.chunk_idx) for h in out] == [("b", 0), ("a", 0), ("b", 1)]
    assert [h.matched_by for h in out] == [
        ["words", "meaning", "citation_prior"],
        ["words"],
        ["words", "meaning", "citation_prior"],
    ]
    assert out[1] is a  # an uncredited hit is served as it was
    # One read: the request's org, each document once, within the receipts' retention.
    days = int(settings.retention_read_receipts_days)
    assert read.reads == [(ORG, [("document", NS, "a"), ("document", NS, "b")], days)]


async def test_a_hit_another_step_placed_keeps_its_slot_and_carries_no_reason(
    credits: Any,
) -> None:
    credits({uri: 9 for uri in ("g", "lowered", "replaced", "noise", "z")})
    placed = [
        _hit("g", 0.1, glossary_name="ARR"),
        _lowered(_hit("lowered", 0.1)),
        _hit(
            "replaced",
            0.1,
            replaced_by=ReplacedByOut(readable=True, namespace=NS, source_uri="new"),
        ),
        _hit("noise", 0.1, noise=True),
    ]
    hits = [_hit("a", 0.9), *placed, _hit("z", 0.5)]
    out = await citation_prior.apply_to_models(ORG, hits, 1.0)
    assert [h.source_uri for h in out] == ["z", "g", "lowered", "replaced", "noise", "a"]
    assert all(h is p for h, p in zip(out[1:5], placed, strict=True))


async def test_an_unread_credit_store_keeps_the_order_and_says_so(credits: Any) -> None:
    credits(ConnectionError("credit store away"))
    degradations.begin()
    hits = [_hit("a", 0.5), _hit("b", 0.4)]
    assert await citation_prior.apply_to_models(ORG, hits, 0.5) is hits
    assert degradations.current() == ["citation_prior: order_kept (ConnectionError)"]


async def test_a_credit_read_past_its_time_keeps_the_order_and_says_so(credits: Any) -> None:
    credits({"b": 2}, delay_s=60)
    degradations.begin()
    hits = [h.model_dump() for h in (_hit("a", 0.5), _hit("b", 0.5))]
    assert await citation_prior.apply_to_dicts(ORG, hits, 0.5, within_s=0.05) is hits
    assert degradations.current() == ["citation_prior: order_kept (TimeoutError)"]


async def test_no_credit_keeps_the_very_hits(credits: Any) -> None:
    credits({})
    hits = [_hit("a", 0.5), _hit("b", 0.4)]
    assert await citation_prior.apply_to_models(ORG, hits, 0.5) is hits


async def test_the_dumped_hits_move_as_the_models_do(credits: Any) -> None:
    """Fails when the dict path reads a field otherwise than the model path, reorders
    keys or loses a lowered hit, which a dump no longer marks."""
    credits({"b": 3, "c": 3, "lowered": 3})
    models = [
        _hit("a", 0.5, "literal"),
        _hit("b", 0.4, "literal"),
        _hit("c", 0.45, rerank_score=0.2),
        _lowered(_hit("lowered", 0.1)),
        _hit("d", 0.3, rerank_score=0.25),
    ]
    want = [h.model_dump() for h in await citation_prior.apply_to_models(ORG, models, 0.5)]
    lowered = {(NS, "lowered", 0)}
    got = await citation_prior.apply_to_dicts(
        ORG, [h.model_dump() for h in models], 0.5, lowered=lowered
    )
    assert got == want and [list(h) for h in got] == [list(h) for h in want]
    assert [h["source_uri"] for h in got] == ["b", "a", "c", "lowered", "d"]


async def test_knowledge_search_reorders_what_it_serves(
    credits: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = [_hit("a", 0.6), _hit("b", 0.6)]

    async def ordinary(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=list(hits), embedding_model="fake")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    read = credits({"b": 1})
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="q")
    plain = await knowledge_search.handle_knowledge_search(asked)
    assert plain.results == hits and all(h is o for h, o in zip(plain.results, hits, strict=True))
    assert read.reads == []
    primed = asked.model_copy(update={"citation_prior": 0.5})
    out = await knowledge_search.handle_knowledge_search(primed)
    assert [(h.source_uri, h.matched_by[-1]) for h in out.results] == [
        ("b", "citation_prior"),
        ("a", "meaning"),
    ]


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> list[_SearchHit]:
    """`search.query` over stand-ins under a folder filter, so its knowledge section alone
    runs: the knowledge search answers the hits the test puts in the list."""
    served: list[_SearchHit] = []

    async def resolve(inp: Any) -> knowledge_search.SearchRequest:
        return knowledge_search.SearchRequest(inp.model_copy(deep=True), (inp.namespace,), ())

    async def prepare(org: str, _ns: Any, *, keeps_stale: bool = False) -> Any:
        return source_access.ReadPlan(org, keeps_stale=keeps_stale)

    async def knowledge(_request: Any, _plan: Any) -> knowledge_search.CheckedSearch:
        output = KnowledgeSearchOutput(results=list(served), embedding_model="fake")
        return knowledge_search.CheckedSearch(output, None, SimpleNamespace(marked=False), [], 0)

    async def namespaces(_org: str, namespace: str, *_a: Any) -> tuple[list[str], list[str]]:
        return [namespace], []

    async def all_hits(hits: Any, *_a: Any) -> Any:
        return hits

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(knowledge_search, "run_checked_search", knowledge)
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare", prepare)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr(fanout, "served_hits", all_hits)
    monkeypatch.setattr(fanout, "request_scope", lambda: SimpleNamespace(narrowed=False))
    return served


@pytest.mark.parametrize("prior", [0.0, 0.5])
async def test_search_query_reorders_its_knowledge_section_and_keeps_a_lowered_hit(
    credits: Any, documents: list[_SearchHit], prior: float
) -> None:
    read = credits({"b": 2, "lowered": 9})
    documents.extend([_hit("a", 0.6), _lowered(_hit("lowered", 0.5)), _hit("b", 0.6)])
    plan = await search_plan(
        org=ORG,
        namespace=NS,
        query="q",
        namespace_scope="this",
        uri_prefix=["docs/"],
        min_similarity=0.0,
        citation_prior=prior,
    )
    payload, _ = await fanout.search_sections(plan, NO_DEADLINE)
    served = [(h["source_uri"], h["matched_by"][-1]) for h in payload["knowledge"]["results"]]
    if prior == 0:
        assert served == [("a", "meaning"), ("lowered", "meaning"), ("b", "meaning")]
        assert read.reads == []
    else:
        assert served == [("b", "citation_prior"), ("lowered", "meaning"), ("a", "meaning")]


class _Left:
    """A deadline `left_s` seconds away whenever it is read."""

    def __init__(self, left_s: float) -> None:
        self.left_s = left_s

    def left(self) -> float:
        return self.left_s


async def test_search_query_reads_credits_within_its_deadline(
    credits: Any, documents: list[_SearchHit]
) -> None:
    """Fails when the credit read, the one step after the sections' deadline, waits on a
    slow store past it."""
    credits({"b": 2}, delay_s=60)
    documents.extend([_hit("a", 0.6), _hit("b", 0.6)])
    plan = await search_plan(
        org=ORG,
        namespace=NS,
        query="q",
        namespace_scope="this",
        uri_prefix=["docs/"],
        min_similarity=0.0,
        citation_prior=0.5,
    )
    degradations.begin()
    async with asyncio.timeout(30):
        payload, _ = await fanout.search_sections(plan, _Left(0.5))
    assert [h["source_uri"] for h in payload["knowledge"]["results"]] == ["a", "b"]
    assert "citation_prior: order_kept (TimeoutError)" in degradations.current()


@pytest.mark.parametrize("value", [-0.1, 1.1])
@pytest.mark.parametrize("model", [KnowledgeSearchInput, SearchInput])
def test_a_prior_outside_zero_to_one_is_refused(model: Any, value: float) -> None:
    with pytest.raises(ValidationError, match="citation_prior"):
        model(org=ORG, namespace=NS, query="q", citation_prior=value)


def test_knowledge_search_refuses_the_prior_on_a_search_ordered_by_date() -> None:
    with pytest.raises(ValidationError, match="order"):
        KnowledgeSearchInput(
            org=ORG,
            namespace=NS,
            query="q",
            search_mode="lexical",
            order="recent",
            citation_prior=0.5,
        )
    assert (
        KnowledgeSearchInput(org=ORG, namespace=NS, query="q", order="recent").citation_prior == 0
    )


def test_knowledge_search_refuses_the_prior_at_another_time() -> None:
    asked = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        known_as_of=AT,  # type: ignore[arg-type]
        citation_prior=0.5,
    )
    with pytest.raises(PastTimeUnsupportedError, match="citation_prior"):
        past_time._check_search(asked)
    past_time._check_search(asked.model_copy(update={"citation_prior": 0.0}))


@pytest.mark.parametrize("field", ["known_as_of", "as_of"])
def test_search_query_refuses_the_prior_with_a_time_field(field: str) -> None:
    """Fails when a search at another time, which reads the memory section alone, takes
    a prior it cannot apply."""
    asked = SearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        namespace_scope="this",
        citation_prior=0.5,
        **{field: AT},
    )
    with pytest.raises(PastTimeUnsupportedError, match="citation_prior"):
        asyncio.run(handler.handle_search(asked))

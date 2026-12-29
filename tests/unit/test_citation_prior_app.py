"""The citation prior on the two searches: a prior of 0 reads nothing and serves the very
hits, a credited hit moves and gains the match reason last, a placed hit keeps its slot
and no hit crosses it, a demoted passage bots or agents wrote stays below the rest, an
unread credit store and one that answers past the search's deadline keep the order with a
note, `knowledge.search` names its rechecks by the order it serves, the dumped hits of
`search.query` move as the models of `knowledge.search` do, a read of mirrored items reads
its credits as private work, and each op refuses the prior where it reads no credit."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import errors, request_work
from server.core.diagnostics import codes_only
from server.core.errors import PastTimeUnsupportedError
from server.core.read_envelope import CoverageNotes
from server.knowledge.api.models_anchors import ReplacedByOut
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import citation_prior, knowledge_search, past_time, source_access
from server.knowledge.domain.provenance import MachineAuthored
from server.knowledge.store import citation_credits as credits_store
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import fanout, handler
from server.memory.app.loom_search import sections as loom_sections
from server.memory.app.loom_search.sections import SearchPlan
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


async def _reordered(
    hits: list[_SearchHit], prior: float, machine_authored: MachineAuthored = "demote"
) -> list[_SearchHit]:
    """`knowledge.search`'s results under the prior, by default as its default
    `machine_authored` serves them."""
    return await citation_prior.apply_to_models(ORG, hits, prior, machine_authored=machine_authored)


def _lowered(hit: _SearchHit) -> _SearchHit:
    hit._lowered_by = ""  # an open mark on the document ranks it lower
    return hit


class _Credits:
    """`credit_counts` answering `counts` after `delay_s` seconds, recording each read and
    whether it ran as private work."""

    def __init__(self, counts: dict[str, int] | BaseException, delay_s: float = 0.0) -> None:
        self.counts, self.delay_s, self.reads, self.private = counts, delay_s, [], []

    async def __call__(
        self, org: str, items: Sequence[tuple[str, str, str]], *, days: int, **_: Any
    ) -> dict[tuple[str, str, str], int]:
        self.reads.append((org, list(items), days))
        self.private.append(codes_only())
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
    assert await _reordered(hits, 0.0) is hits
    assert await citation_prior.apply_to_dicts(ORG, dumped, 0.0, lowered=(), within_s=1) is dumped
    assert await _reordered([], 0.5) == []
    assert read.reads == []


async def test_a_credited_hit_moves_and_gains_the_reason_last(credits: Any) -> None:
    read = credits({"b": 2})
    a, b, b2 = _hit("a", 0.6, "words"), _hit("b", 0.6), _hit("b", 0.3, chunk=1)
    out = await _reordered([a, b, b2], 0.5)
    assert [(h.source_uri, h.chunk_idx) for h in out] == [("b", 0), ("b", 1), ("a", 0)]
    assert [h.matched_by for h in out] == [
        ["words", "meaning", "citation_prior"],
        ["words", "meaning", "citation_prior"],
        ["words"],
    ]
    assert out[2] is a  # an uncredited hit is served as it was
    # One read: the request's org, each document once, within the receipts' retention.
    days = int(settings.retention_read_receipts_days)
    assert read.reads == [(ORG, [("document", NS, "a"), ("document", NS, "b")], days)]


async def test_a_place_weighs_as_the_searchs_fusion_weighs_a_rank(
    credits: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the prior weighs a place by a k of its own: at prior 0.4 the credited
    second hit passes the first under fusion's default k (1.4 / 62 above 1 / 61), and not
    under a k of 1 (1.4 / 3 below 1 / 2)."""
    credits({"b": 1})
    hits = [_hit("a", 0.6), _hit("b", 0.5)]
    assert [h.source_uri for h in await _reordered(hits, 0.4)] == [
        "b",
        "a",
    ]
    monkeypatch.setattr(settings, "search_fusion_rrf_k", 1)
    assert [h.source_uri for h in await _reordered(hits, 0.4)] == [
        "a",
        "b",
    ]


async def test_a_hit_another_step_placed_keeps_its_slot_and_carries_no_reason(
    credits: Any,
) -> None:
    """The free hits on each side of the placed ones reorder there: z passes a, y passes b.
    Only the free hits' credits are read."""
    read = credits({uri: 9 for uri in ("g", "lowered", "replaced", "noise", "y", "z")})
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
    hits = [_hit("a", 0.9), _hit("z", 0.5), *placed, _hit("b", 0.4), _hit("y", 0.3)]
    out = await _reordered(hits, 1.0)
    assert [h.source_uri for h in out] == ["z", "a", "g", "lowered", "replaced", "noise", "y", "b"]
    assert all(h is p for h, p in zip(out[2:6], placed, strict=True))
    assert [items for _, items, _ in read.reads] == [[("document", NS, u) for u in "abyz"]]
    # A page of placed hits alone reads nothing: the prior cannot move any of them.
    placed.append(_hit("graph", 0.1, link_score=1.5, ranked_by="link_graph"))
    assert await _reordered(placed, 1.0) is placed
    assert len(read.reads) == 1


async def test_no_hit_crosses_a_noise_section_or_a_lowered_hit(credits: Any) -> None:
    """Fails when a credited hit below a placed one rises past it and pushes a hit from
    above it to below: a close hit under the noise section, or a fresh peer under the hit
    an open mark moved below it."""
    credits({"f1": 1, "f2": 1})
    close = [_hit("c1", 0.9), _hit("c2", 0.8), _hit("n1", 0.7, noise=True), _hit("f1", 0.6)]
    out = await _reordered(close, 0.05)
    assert [h.source_uri for h in out] == ["c1", "c2", "n1", "f1"]
    fresh = [_hit("p1", 0.9), _hit("p2", 0.8), _lowered(_hit("lowered", 0.95)), _hit("f2", 0.6)]
    out = await _reordered(fresh, 1.0)
    assert [h.source_uri for h in out] == ["p1", "p2", "lowered", "f2"]


def _people_then_agent() -> list[_SearchHit]:
    """A person's passage, one by an unknown author and, demoted below them, an agent's."""
    return [
        _hit("h1", 0.9, author_kind="person"),
        _hit("h2", 0.8),
        _hit("m", 0.95, author_kind="agent"),
    ]


async def test_a_credited_agents_passage_stays_below_peoples_passages(credits: Any) -> None:
    """Fails when the run joins the passages `machine_authored: demote` served after the
    rest to the hits above them: the agent's m (2 / 63) would pass both others (1 / 61,
    1 / 62). `search.query`, whose knowledge section always demotes, keeps them too."""
    credits({"m": 2})
    hits = _people_then_agent()
    out = await _reordered(hits, 1.0)
    assert [(h.source_uri, h.matched_by[-1]) for h in out] == [
        ("h1", "meaning"),
        ("h2", "meaning"),
        ("m", "citation_prior"),
    ]
    dumped = await citation_prior.apply_to_dicts(
        ORG, [h.model_dump() for h in hits], 1.0, lowered=(), within_s=math.inf
    )
    assert [h["source_uri"] for h in dumped] == ["h1", "h2", "m"]
    # Under `include` the passages bots or agents wrote rank among the rest.
    included = await _reordered(hits, 1.0, "include")
    assert [h.source_uri for h in included] == ["m", "h1", "h2"]


async def test_an_unread_credit_store_keeps_the_order_and_says_so(credits: Any) -> None:
    credits(ConnectionError("credit store away"))
    degradations.begin()
    hits = [_hit("a", 0.5), _hit("b", 0.4)]
    assert await _reordered(hits, 0.5) is hits
    assert degradations.current() == ["citation_prior: order_kept (ConnectionError)"]


async def test_a_credit_read_past_its_time_keeps_the_order_and_says_so(credits: Any) -> None:
    credits({"b": 2}, delay_s=60)
    degradations.begin()
    hits = [h.model_dump() for h in (_hit("a", 0.5), _hit("b", 0.5))]
    assert await citation_prior.apply_to_dicts(ORG, hits, 0.5, lowered=(), within_s=0.05) is hits
    assert degradations.current() == ["citation_prior: order_kept (TimeoutError)"]


async def test_no_credit_keeps_the_very_hits(credits: Any) -> None:
    credits({})
    hits = [_hit("a", 0.5), _hit("b", 0.4)]
    assert await _reordered(hits, 0.5) is hits


async def test_the_dumped_hits_move_as_the_models_do(credits: Any) -> None:
    """Fails when the dict path reads a field otherwise than the model path, reorders
    keys or loses a lowered hit, which a dump no longer marks. At a small prior only a
    tie moves a hit: b ties a on `score`, f ties e on `rerank_score`, and d ties nothing,
    since a reranker ordered it without a score (`ranked_by`)."""
    credits({"b": 3, "d": 3, "f": 3, "lowered": 3})
    unscored, scored = "rerank:builtin:openai", "rerank:builtin:local"
    models = [
        _hit("a", 0.5, "literal"),
        _hit("b", 0.5, "literal"),
        _hit("c", 0.3, ranked_by=unscored),
        _lowered(_hit("lowered", 0.1)),
        _hit("d", 0.3, ranked_by=unscored),
        _hit("e", 0.2, rerank_score=0.25, ranked_by=scored),
        _hit("f", 0.1, rerank_score=0.25, ranked_by=scored),
    ]
    want = [h.model_dump() for h in await _reordered(models, 0.01)]
    lowered = {(NS, "lowered", 0)}
    got = await citation_prior.apply_to_dicts(
        ORG, [h.model_dump() for h in models], 0.01, lowered=lowered, within_s=math.inf
    )
    assert got == want and [list(h) for h in got] == [list(h) for h in want]
    assert [h["source_uri"] for h in got] == ["b", "a", "c", "lowered", "d", "f", "e"]


async def test_a_head_a_reranker_ordered_without_scores_moves_by_place(credits: Any) -> None:
    """Fails when the fused scores, which did not order a reranked head, weigh its hits:
    their running minimum ties b, c and d, and a credited d passes b and c at any prior."""
    credits({"d": 1})
    by = "rerank:builtin:openai"
    hits = [
        _hit(uri, s, ranked_by=by)
        for uri, s in zip("abcd", (0.030, 0.016, 0.033, 0.025), strict=True)
    ]
    out = await _reordered(hits, 0.01)
    assert [(h.source_uri, h.matched_by[-1]) for h in out] == [
        ("a", "meaning"),
        ("b", "meaning"),
        ("c", "meaning"),
        ("d", "citation_prior"),
    ]


async def test_negative_rerank_scores_move_by_place(credits: Any) -> None:
    """Fails when a cross-encoder's negative logits floor at 0: every hit from the first
    negative one would tie, and a credited last hit would pass them all at any prior."""
    credits({"d": 1})
    by = "rerank:builtin:local"
    logits = (-0.3, -2.0, -5.0, -6.0)
    hits = [
        _hit(uri, 0.02, rerank_score=r, ranked_by=by) for uri, r in zip("abcd", logits, strict=True)
    ]
    assert [h.source_uri for h in await _reordered(hits, 0.01)] == [
        "a",
        "b",
        "c",
        "d",
    ]
    out = await _reordered(hits, 1.0)
    assert [h.source_uri for h in out] == ["d", "a", "b", "c"]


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


async def test_knowledge_search_names_the_rechecks_by_the_order_it_serves(
    credits: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the coverage names the rechecks against the order before the prior: the
    credited per-item hit b, which no recheck admitted, moves above the admitted a into the
    one rechecked place, so the answer names it."""
    hits = [_hit("a", 0.6, ref="doc:a"), _hit("b", 0.6, ref="doc:b")]

    async def ordinary(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        output = KnowledgeSearchOutput(results=list(hits), embedding_model="fake")
        output._coverage_notes.add(
            CoverageNotes(rechecked=1, per_item_refs={"doc:a", "doc:b"}, admitted_refs={"doc:a"})
        )
        return output

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    credits({"b": 1})
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=1)
    plain = await knowledge_search.handle_knowledge_search(asked)
    assert plain.coverage is not None and plain.coverage.recheck_unavailable == []
    primed = asked.model_copy(update={"citation_prior": 0.5})
    out = await knowledge_search.handle_knowledge_search(primed)
    assert [h.source_uri for h in out.results] == ["b", "a"]
    assert out.coverage is not None and out.coverage.recheck_unavailable == ["doc:b"]


@pytest.mark.parametrize(
    ("mode", "served"), [("demote", ["h1", "h2", "m"]), ("include", ["m", "h1", "h2"])]
)
async def test_knowledge_search_keeps_the_machine_order_it_served(
    credits: Any, monkeypatch: pytest.MonkeyPatch, mode: MachineAuthored, served: list[str]
) -> None:
    """Fails when the search reorders under a `machine_authored` other than the request's."""
    hits = _people_then_agent()

    async def ordinary(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=list(hits), embedding_model="fake")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    credits({"m": 2})
    asked = KnowledgeSearchInput(
        org=ORG, namespace=NS, query="q", citation_prior=1.0, machine_authored=mode
    )
    out = await knowledge_search.handle_knowledge_search(asked)
    assert [h.source_uri for h in out.results] == served


async def test_knowledge_search_reads_credits_within_its_budget(
    credits: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the credit read of a search that spent its budget waits on a slow store
    for longer than the least time the read gets."""
    hits = [_hit("a", 0.6), _hit("b", 0.6)]

    async def ordinary(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=list(hits), embedding_model="fake")

    asked: list[str] = []

    def spent(op: str) -> float:
        asked.append(op)
        return 0.0

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    monkeypatch.setattr(citation_prior, "request_time_left_s", spent)
    credits({"b": 2}, delay_s=60)
    degradations.begin()
    primed = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", citation_prior=0.5)
    async with asyncio.timeout(30):
        out = await knowledge_search.handle_knowledge_search(primed)
    assert [h.source_uri for h in out.results] == ["a", "b"]
    assert "citation_prior: order_kept (TimeoutError)" in degradations.current()
    assert asked == ["knowledge.search"]


@pytest.mark.parametrize("marked", [False, True])
async def test_knowledge_search_over_mirrored_items_reads_credits_as_private_work(
    credits: Any, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """Fails when a search that read mirrored items reads their credits outside private
    work, whose statement and span would carry the mirrored hits' names."""
    hits = [_hit("a", 0.6), _hit("b", 0.6)]

    async def ordinary(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        if marked:
            assert request_work.mark_mirrored()  # as a plan with a mirrored source marks it
        return KnowledgeSearchOutput(results=list(hits), embedding_model="fake")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    read = credits({"b": 1})
    primed = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", citation_prior=0.5)
    with request_work.bind(request_work.RequestWork()):
        out = await knowledge_search.handle_knowledge_search(primed)
    assert [h.source_uri for h in out.results] == ["b", "a"]
    assert read.private == [marked]


def _stand_ins(monkeypatch: pytest.MonkeyPatch, *, marked: bool) -> list[_SearchHit]:
    """`search.query` over stand-ins under a folder filter, so its knowledge section alone
    runs: the knowledge search answers the hits the test puts in the list. `marked`: its
    read plan reads mirrored items, as private work."""
    served: list[_SearchHit] = []

    async def resolve(inp: Any, *, scope: Any = None) -> knowledge_search.SearchRequest:
        return knowledge_search.SearchRequest(inp.model_copy(deep=True), (inp.namespace,), ())

    async def prepare(
        org: str, _ns: Any, *, keeps_stale: bool = False, counts_left_out: bool = False
    ) -> Any:
        return source_access.ReadPlan(org, keeps_stale=keeps_stale, marked=marked)

    async def knowledge(_request: Any, _plan: Any) -> knowledge_search.CheckedSearch:
        output = KnowledgeSearchOutput(results=list(served), embedding_model="fake")
        renderer = SimpleNamespace(marked=marked)
        return knowledge_search.CheckedSearch(output, None, renderer, [], 0)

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


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> list[_SearchHit]:
    return _stand_ins(monkeypatch, marked=False)


@pytest.fixture
def mirrored_documents(monkeypatch: pytest.MonkeyPatch) -> list[_SearchHit]:
    return _stand_ins(monkeypatch, marked=True)


async def _knowledge_plan(prior: float) -> SearchPlan:
    return await search_plan(
        org=ORG,
        namespace=NS,
        query="q",
        namespace_scope="this",
        uri_prefix=["docs/"],
        min_similarity=0.0,
        citation_prior=prior,
    )


@pytest.mark.parametrize("prior", [0.0, 0.5])
async def test_search_query_reorders_its_knowledge_section_and_keeps_a_lowered_hit(
    credits: Any, documents: list[_SearchHit], prior: float
) -> None:
    read = credits({"b": 2, "lowered": 9, "c": 9})
    documents.extend(
        [_hit("a", 0.6), _hit("b", 0.6), _lowered(_hit("lowered", 0.5)), _hit("c", 0.4)]
    )
    payload, _ = await fanout.search_sections(await _knowledge_plan(prior), NO_DEADLINE)
    served = [(h["source_uri"], h["matched_by"][-1]) for h in payload["knowledge"]["results"]]
    if prior == 0:
        assert served == [
            ("a", "meaning"),
            ("b", "meaning"),
            ("lowered", "meaning"),
            ("c", "meaning"),
        ]
        assert read.reads == []
    else:
        # The most cited c stays below the lowered hit: the prior moves no hit across it.
        assert served == [
            ("b", "citation_prior"),
            ("a", "meaning"),
            ("lowered", "meaning"),
            ("c", "citation_prior"),
        ]


async def test_search_query_over_mirrored_items_keeps_a_lowered_hits_slot(
    credits: Any, mirrored_documents: list[_SearchHit], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hits an open mark ranked lower are lost on the way through the
    section's last step (`finish_section`), which a read of mirrored items runs once every
    section answered, under private work that notes none of them on the request: the most
    cited c would then cross the lowered hit."""
    finished: list[str] = []
    finish_section = fanout.finish_section

    async def finish(result: Any, *args: Any) -> Any:
        finished.append(result.name)
        return await finish_section(result, *args)

    monkeypatch.setattr(fanout, "finish_section", finish)
    credits({"b": 2, "lowered": 9, "c": 9})
    mirrored_documents.extend(
        [_hit("a", 0.6), _hit("b", 0.6), _lowered(_hit("lowered", 0.5)), _hit("c", 0.4)]
    )
    payload, _ = await fanout.search_sections(await _knowledge_plan(0.5), NO_DEADLINE)
    assert finished == ["knowledge"]
    assert [(h["source_uri"], h["matched_by"][-1]) for h in payload["knowledge"]["results"]] == [
        ("b", "citation_prior"),
        ("a", "meaning"),
        ("lowered", "meaning"),
        ("c", "citation_prior"),
    ]


class _AfterSections:
    """A deadline that cuts no section and is `left_s` seconds away once they returned."""

    def __init__(self, left_s: float) -> None:
        self.left_s, self.returned = left_s, False

    def left(self) -> float:
        return self.left_s if self.returned else math.inf


async def test_search_query_reads_credits_within_its_deadline(
    credits: Any, documents: list[_SearchHit], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the credit read, the one step after the sections' deadline, waits on a
    slow store past it."""
    deadline = _AfterSections(0.05)

    async def sections(*args: Any) -> Any:
        results = await loom_sections.run_sections(*args)
        deadline.returned = True
        return results

    monkeypatch.setattr(fanout, "run_sections", sections)
    credits({"b": 2}, delay_s=60)
    documents.extend([_hit("a", 0.6), _hit("b", 0.6)])
    plan = await _knowledge_plan(0.5)
    degradations.begin()
    async with asyncio.timeout(30):
        payload, _ = await fanout.search_sections(plan, deadline)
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
        past_time.check_search(asked)
    past_time.check_search(asked.model_copy(update={"citation_prior": 0.0}))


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


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"query": "q", "order": "recent"}, id="order-recent"),
        pytest.param({"query": "", "uri_prefix": ["docs/"]}, id="a-query-of-no-word"),
    ],
)
def test_search_query_refuses_the_prior_in_date_order(asked: dict[str, Any]) -> None:
    """Fails when a search.query that lists by date, as sent or for a query of no word,
    takes a prior that reorders by relevance."""
    request = SearchInput(
        org=ORG, namespace=NS, namespace_scope="this", citation_prior=0.5, **asked
    )
    with pytest.raises(errors.ValidationError, match="citation_prior"):
        asyncio.run(handler.handle_search(request))

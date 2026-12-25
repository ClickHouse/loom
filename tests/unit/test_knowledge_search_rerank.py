"""knowledge.search's rerank stage: which reranker a call uses, what each candidate
shows it, the time its call may take, and that a skipped rerank keeps the fused order and
names why. CH-free."""

from __future__ import annotations

import math
from typing import Any

import pytest

from server.core import cut_deadline
from server.core.read_envelope import RerankLeg
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, _SearchHit
from server.knowledge.app import knowledge_search as ks
from server.knowledge.domain.chunking import rerank_excerpt
from server.memory.app import rerank as rerank_mod
from server.observability import degradations
from server.settings import settings
from tests.unit.fusion_fake import DEFAULT_FUSION

# What `degraded` names when a search.query section's cut leaves the fused order.
_SECTION_CUT = "rerank: input_order_kept (section cut)"


def _input(**kw: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput(org="o", namespace="n", query="refunds", **kw)


def _hit(uri: str, idx: int = 0) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=idx,
        content=f"text of {uri}",
        tags=[],
        distance=0.5,
        similarity=0.5,
        namespace="n",
    )


def _applied(ordered: list[Any]) -> rerank_mod.RerankOutcome:
    return rerank_mod.RerankOutcome(ordered, "applied")


def test_the_request_names_the_reranker_else_the_deployment_default(monkeypatch) -> None:
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:openai")
    assert ks._rerank_endpoint(_input()) == "builtin:openai"
    assert ks._rerank_endpoint(_input(rerank="none")) == ""
    assert ks._rerank_endpoint(_input(rerank="builtin:cohere")) == "builtin:cohere"
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "")
    assert ks._rerank_endpoint(_input()) == ""
    # "none" as the default is no reranker, and widens no pool
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "none")
    assert ks._rerank_endpoint(_input()) == ""


def test_an_llm_free_read_reranks_only_as_named_and_never_with_the_llm(monkeypatch) -> None:
    from server.core import llm_free

    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:cohere")
    token = llm_free._read.set(True)
    try:
        assert ks._rerank_endpoint(_input()) == ""  # the default is a model call
        assert ks._rerank_endpoint(_input(rerank="builtin:openai")) == ""
        assert ks._rerank_endpoint(_input(rerank="builtin:cohere")) == "builtin:cohere"
    finally:
        llm_free._read.reset(token)


def test_a_default_no_request_may_name_reranks_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "https://example.com/r")
    assert ks._rerank_endpoint(_input()) == ""
    # a runtime override to Cohere while the gateway is required: boot never saw it
    monkeypatch.setattr(settings, "inference_gateway_required", True)
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:cohere")
    assert ks._rerank_endpoint(_input()) == ""


def test_a_url_is_no_reranker_a_request_may_name() -> None:
    with pytest.raises(ValueError):
        _input(rerank="https://example.com/rerank")


@pytest.mark.asyncio
async def test_the_head_takes_the_rerankers_order_and_shows_each_chunks_context(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 2)
    monkeypatch.setattr(settings, "knowledge_search_rerank_excerpt_chars", 30)
    seen: dict[str, Any] = {}

    async def _reversed(**kw: Any) -> rerank_mod.RerankOutcome:
        seen.update(kw)
        return _applied(list(reversed(kw["candidates"])))

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _reversed)
    hits = [_hit("a.md"), _hit("b.md"), _hit("c.md")]
    hits[0]._context = "Lantern handbook > Refunds"
    out, reranked, leg, called = await ks._rerank("builtin:openai", "refunds", hits, 2, org="o")
    assert leg == RerankLeg(endpoint="builtin:openai", state="applied") and called
    # the head of two is reversed; the third stays after it
    assert [h.source_uri for h in out] == ["b.md", "a.md", "c.md"]
    assert reranked == out[:2]
    excerpts = [c.content_excerpt for c in seen["candidates"]]
    # the context takes at most half the excerpt, then the chunk's own text follows
    assert excerpts == ["Lantern handboo\n\ntext of a.md", "text of b.md"]
    assert seen["endpoint"] == "builtin:openai" and seen["query"] == "refunds"
    # the excerpt the reranker latency profile builds is the one the search sends
    assert excerpts == [rerank_excerpt(h._context, h.content, 30) for h in hits[:2]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "words"),
    [
        ("timeout", "Rerank skipped: timed out."),
        ("error", "Rerank skipped: the endpoint failed."),
        ("unavailable", "Rerank skipped: the reranker was unavailable."),
        ("too_few", "Rerank skipped: too few candidates."),
        ("not_configured", "Rerank skipped: endpoint not configured."),
    ],
)
async def test_a_skipped_rerank_keeps_the_fused_order_and_says_why(
    monkeypatch, reason: str, words: str
) -> None:
    """Fails when a rerank the service skipped reorders or scores a hit, or its leg does
    not name the reason in the words every reader prints."""

    async def _skipped(**kw: Any) -> rerank_mod.RerankOutcome:
        return rerank_mod.RerankOutcome(kw["candidates"], "skipped", reason)  # type: ignore[arg-type]

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _skipped)
    hits = [_hit("a.md"), _hit("b.md")]
    out, reranked, leg, called = await ks._rerank("acme", "q", hits, 30, org="o")
    assert out is hits and reranked == []
    # only a call that timed out or failed reached the reranker
    assert called is (reason in ("timeout", "error"))
    assert leg == RerankLeg(endpoint="acme", state="skipped", reason=reason, words=words)
    assert [h.rerank_score for h in hits] == [None, None]


@pytest.mark.asyncio
async def test_an_unscored_order_that_agrees_with_fusion_still_ranked_the_page(
    monkeypatch,
) -> None:
    """Fails when a reranker's order is taken for a skip because it equals the fused one."""

    async def _agreed(**kw: Any) -> rerank_mod.RerankOutcome:
        return _applied(list(kw["candidates"]))

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _agreed)
    hits = [_hit("a.md"), _hit("b.md")]
    out, reranked, leg, _ = await ks._rerank("builtin:openai", "q", hits, 30, org="o")
    assert [h.source_uri for h in out] == ["a.md", "b.md"]
    assert reranked == out and leg.state == "applied"


@pytest.mark.asyncio
async def test_a_literal_hit_leads_and_is_not_sent_to_the_reranker(monkeypatch) -> None:
    """Fails when a hit the request's literal matched is sent to the reranker, or loses
    the first place to a hit the reranker ordered."""
    sent: list[str] = []

    async def _reversed(**kw: Any) -> rerank_mod.RerankOutcome:
        sent.extend(c.content_excerpt for c in kw["candidates"])
        return _applied(list(reversed(kw["candidates"])))

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _reversed)
    hits = [_hit("a.md"), _hit("b.md"), _hit("c.md"), _hit("d.md")]
    hits[0].matched_by = ["literal", "words"]
    out, reranked, _, _ = await ks._rerank("builtin:openai", "q", hits, 2, org="o")
    assert sent == ["text of b.md", "text of c.md"]
    assert [h.source_uri for h in out] == ["a.md", "c.md", "b.md", "d.md"]
    assert [h.source_uri for h in reranked] == ["c.md", "b.md"]


@pytest.mark.asyncio
async def test_a_contains_search_whose_every_hit_is_literal_is_reranked(monkeypatch) -> None:
    """Fails when a search whose hits all hold its `contains` string, so all count as
    literal matches, pins every hit out of the head and skips its reranker as too few."""
    from server.knowledge.app.search import ChunkHit

    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 3)
    hits = [ChunkHit("n", f"{c}.md", 0, f"ERR_42 in {c}", [], distance=0.1) for c in "abcd"]
    seen: list[str] = []
    _stub_handler(monkeypatch, hits, seen=seen)
    out = await ks.handle_knowledge_search(
        _input(rerank="builtin:openai", contains="ERR_42", namespaces=["n"], top_k=4)
    )
    assert seen == ["ERR_42 in a", "ERR_42 in b", "ERR_42 in c"]
    assert [h.source_uri for h in out.results] == ["c.md", "b.md", "a.md", "d.md"]
    assert all("literal" in h.matched_by for h in out.results)
    assert out.reranked_by == "builtin:openai"
    assert out.coverage is not None
    assert out.coverage.legs[0].rerank == RerankLeg(endpoint="builtin:openai", state="applied")


@pytest.mark.asyncio
async def test_the_call_waits_the_endpoints_own_timeout_and_none_is_made_with_no_time_left(
    monkeypatch,
) -> None:
    """Fails when an endpoint's own timeout is not the call's, when what a search.query
    section has left shortens it, or when a call is made with no time left or its skip is
    not named in `degraded`."""
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", '{"acme": {"timeout_s": 2.5}}')
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 8.0)
    waited: list[float] = []

    async def _timed(**kw: Any) -> rerank_mod.RerankOutcome:
        waited.append(kw["timeout_s"])
        return _applied(list(kw["candidates"]))

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _timed)
    hits = [_hit("a.md"), _hit("b.md")]
    await ks._rerank("acme", "q", hits, 30, org="o")
    await ks._rerank("builtin:openai", "q", hits, 30, org="o")
    with cut_deadline.cut_by(lambda: 1.05):
        await ks._rerank("acme", "q", hits, 30, org="o")
    assert waited == [2.5, 8.0, 2.5]
    degradations.begin()
    with cut_deadline.cut_by(lambda: 0.05):
        out, reranked, leg, called = await ks._rerank("acme", "q", hits, 30, org="o")
    assert len(waited) == 3 and not called  # no call
    assert degradations.current() == [_SECTION_CUT]
    assert out is hits and reranked == []
    assert (leg.state, leg.reason) == ("skipped", "timeout")
    assert cut_deadline.left_s() == math.inf


@pytest.mark.asyncio
async def test_a_call_outlasting_what_the_section_had_left_still_orders_the_head(
    monkeypatch,
) -> None:
    """Fails when a call is cut at what a search.query section had left when it began:
    the call is a provider wait, which the section's budget leaves out, so the section is
    not cut while it runs, and an answer within the endpoint's own timeout orders the
    head."""
    import asyncio

    import httpx

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", '{"acme": {"timeout_s": 5}}')

    async def slow(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        await asyncio.sleep(0.3)
        payload = {"ranked": [{"memory_key": "1", "namespace": "", "rank_score": 0.9}]}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(rerank_mod, "_post", slow)
    hits = [_hit("a.md"), _hit("b.md")]
    with cut_deadline.cut_by(lambda: 0.1):
        out, reranked, leg, called = await ks._rerank("acme", "q", hits, 30, org="o")
    assert leg == RerankLeg(endpoint="acme", state="applied") and called
    assert [h.source_uri for h in out] == ["b.md", "a.md"] and reranked == out[:1]


@pytest.mark.asyncio
async def test_a_call_still_running_as_the_section_s_time_runs_out_keeps_the_fused_order(
    monkeypatch,
) -> None:
    """Fails when a call outlives what a search.query section has left while that falls in
    wall time (its least window, once its budget is spent): the section would be cut and
    serve no hit, where it should stop the call first and serve the fused order, the skip
    named `timeout` and in `degraded`, and counted against no endpoint."""
    import asyncio
    import time

    import httpx

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", '{"acme": {"timeout_s": 5}}')
    counted: list[Any] = []
    monkeypatch.setattr(rerank_mod.metrics, "record_rerank", lambda *a, **kw: counted.append(a))

    async def slow(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        await asyncio.sleep(5)
        raise AssertionError("the section's cut stops the call first")

    monkeypatch.setattr(rerank_mod, "_post", slow)
    hits = [_hit("a.md"), _hit("b.md")]
    degradations.begin()
    cut = time.monotonic() + 0.3
    # The section's own wait cancels it at its cut, as `sections.run_sections` does.
    async with asyncio.timeout(0.3):
        with cut_deadline.cut_by(lambda: cut - time.monotonic()):
            out, reranked, leg, called = await ks._rerank("acme", "q", hits, 30, org="o")
    assert out is hits and reranked == [] and called
    assert leg == RerankLeg(
        endpoint="acme", state="skipped", reason="timeout", words="Rerank skipped: timed out."
    )
    assert [h.rerank_score for h in hits] == [None, None] and counted == []
    assert degradations.current() == [_SECTION_CUT]


@pytest.mark.asyncio
async def test_a_mirrored_page_stops_its_rerank_in_time_for_its_proof_checks(
    monkeypatch,
) -> None:
    """Fails when a call on a page of mirrored copies is stopped as late as one on any
    page: the proof checks the page takes after it, after the call and once its documents
    are read, each as long as the one before the call, would run past the section's cut,
    and the section would serve no hit."""
    import asyncio
    import time

    import httpx

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", '{"acme": {"timeout_s": 5}}')
    # a reserve wide enough that a loaded runner does not decide the case
    monkeypatch.setattr(ks, "_RERANK_RESERVE_S", 0.15)

    async def slow(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        await asyncio.sleep(5)
        raise AssertionError("the section's cut stops the call first")

    class _Proofs:
        checks = 0

        async def check(self) -> None:
            await asyncio.sleep(0.1)
            self.checks += 1

    monkeypatch.setattr(rerank_mod, "_post", slow)
    renderer = ks._SearchRenderer(
        input=_input(),
        embedder=None,  # type: ignore[arg-type]
        query_vec=[],
        endpoint="acme",
        pool=30,
        skipped=[],
        marked=False,
        document_fields=False,
        fusion=DEFAULT_FUSION,
    )
    hits = [_hit("a.md"), _hit("b.md")]
    proofs = _Proofs()
    degradations.begin()
    cut = time.monotonic() + 0.8
    # The section's own wait cancels it at its cut, as `sections.run_sections` does.
    async with asyncio.timeout(0.8):
        with cut_deadline.cut_by(lambda: cut - time.monotonic()):
            out, leg, _, _ = await renderer._ranked(hits, None, proofs)  # type: ignore[arg-type]
            await proofs.check()  # the page's check once its documents are read
    assert [h.source_uri for h in out] == ["a.md", "b.md"] and proofs.checks == 3
    assert leg is not None and (leg.state, leg.reason) == ("skipped", "timeout")
    assert degradations.current() == [_SECTION_CUT]


@pytest.mark.asyncio
async def test_a_head_too_short_to_send_is_too_few_with_no_time_left(monkeypatch) -> None:
    """Fails when a head of fewer than two candidates in a search.query section with no
    time left is skipped as timed out and named in `degraded`: there was nothing to send."""
    hits = [_hit("a.md"), _hit("b.md")]
    hits[0].matched_by = ["literal"]  # leads, and is not sent
    degradations.begin()
    with cut_deadline.cut_by(lambda: 0.01):
        out, reranked, leg, called = await ks._rerank("builtin:openai", "q", hits, 30, org="o")
    assert out is hits and reranked == [] and not called
    assert (leg.state, leg.reason) == ("skipped", "too_few")
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_each_reranked_hit_keeps_the_score_the_reranker_gave_it(monkeypatch) -> None:
    """Fails when a hit the reranker ordered does not carry its score, or a hit past the
    head the reranker read carries one."""

    async def _scored(**kw: Any) -> rerank_mod.RerankOutcome:
        for i, c in enumerate(kw["candidates"]):
            c.rank_score = float(i)
        return _applied(kw["candidates"][::-1])

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _scored)
    hits = [_hit("a.md"), _hit("b.md"), _hit("c.md")]
    out, reranked, _, _ = await ks._rerank("builtin:openai", "q", hits, 2, org="o")
    assert reranked == out[:2]
    assert [(h.source_uri, h.rerank_score) for h in out] == [
        ("b.md", 1.0),
        ("a.md", 0.0),
        ("c.md", None),
    ]


@pytest.mark.asyncio
async def test_a_scored_rerank_that_keeps_the_fused_order_still_ranked_the_page(
    monkeypatch,
) -> None:
    """Fails when a reranker that scored every candidate and agreed with the fused order
    is taken for a failed rerank: its scores dropped and its hits labelled `fusion`."""

    async def _agreed(**kw: Any) -> rerank_mod.RerankOutcome:
        for c, score in zip(kw["candidates"], (0.9, 0.4), strict=True):
            c.rank_score = score
        return _applied(kw["candidates"])

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _agreed)
    hits = [_hit("a.md"), _hit("b.md")]
    out, reranked, _, _ = await ks._rerank("builtin:cohere", "q", hits, 30, org="o")
    assert reranked == out
    assert [(h.source_uri, h.rerank_score) for h in out] == [("a.md", 0.9), ("b.md", 0.4)]


@pytest.mark.asyncio
async def test_a_candidate_a_scored_reply_left_out_counts_as_unordered(monkeypatch) -> None:
    """Fails when a candidate a scoring reranker's reply leaves out, which follows the
    scored ones in fused order, counts as one the reranker ordered."""

    async def _two_of_three(**kw: Any) -> rerank_mod.RerankOutcome:
        a, b, c = kw["candidates"]
        b.rank_score, a.rank_score = 0.8, 0.3
        return _applied([b, a, c])

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _two_of_three)
    hits = [_hit("a.md"), _hit("b.md"), _hit("c.md")]
    out, reranked, _, _ = await ks._rerank("acme", "q", hits, 30, org="o")
    assert reranked == out[:2]
    assert [(h.source_uri, h.rerank_score) for h in out] == [
        ("b.md", 0.8),
        ("a.md", 0.3),
        ("c.md", None),
    ]


@pytest.mark.asyncio
async def test_builtin_local_orders_only_the_head_it_scores(monkeypatch) -> None:
    """Fails when a hit past the first `LOCAL_RERANK_TOP`, which builtin:local leaves in
    the fused order unscored, counts as one it ordered."""
    from server.memory.domain.rerank_names import LOCAL_RERANK_TOP

    async def _head_reversed(**kw: Any) -> rerank_mod.RerankOutcome:
        head = kw["candidates"][:LOCAL_RERANK_TOP]
        for i, c in enumerate(head):
            c.rank_score = float(i)
        return _applied(head[::-1] + kw["candidates"][LOCAL_RERANK_TOP:])

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _head_reversed)
    hits = [_hit(f"{i}.md") for i in range(LOCAL_RERANK_TOP + 5)]
    _, reranked, _, _ = await ks._rerank("builtin:local", "q", hits, len(hits), org="o")
    assert len(reranked) == LOCAL_RERANK_TOP


@pytest.mark.asyncio
async def test_the_generic_reply_s_rank_score_reaches_each_candidate(monkeypatch) -> None:
    """Fails when a candidate the endpoint's `ranked` list scores does not carry the score,
    when a score that is no finite number is kept, when a candidate the list leaves out
    gets one, or when a candidate handed back is not the caller's own (memory.search maps
    each back to its row by identity)."""
    import httpx

    payload = {
        "ranked": [
            {"memory_key": "1", "namespace": "", "rank_score": 0.9},
            {"memory_key": "0", "namespace": "", "rank_score": "high"},
        ]
    }

    async def _post(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(rerank_mod, "_post", _post)
    candidates = [rerank_mod.RerankCandidate(str(i), "", "v", "document", 1.0) for i in range(3)]
    out = await rerank_mod.rerank(
        endpoint="acme", prompt_template="", query="q", candidates=candidates, org="o"
    )
    assert [(c.memory_key, c.rank_score) for c in out] == [("1", 0.9), ("0", None), ("2", None)]
    assert [id(c) for c in out] == [id(candidates[i]) for i in (1, 0, 2)]


@pytest.mark.asyncio
async def test_the_hosted_reply_s_relevance_score_reaches_each_candidate(monkeypatch) -> None:
    """Fails when a candidate the hosted reranker's `results` name does not carry its
    `relevance_score`."""
    import httpx

    from server.core import provider_keys

    payload = {"results": [{"index": 1, "relevance_score": 0.8}, {"index": 0}]}

    async def _post(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(provider_keys, "rerank_key", lambda name: "key")
    monkeypatch.setattr(rerank_mod, "_post", _post)
    candidates = [rerank_mod.RerankCandidate(str(i), "", "v", "document", 1.0) for i in range(2)]
    out = await rerank_mod._rerank_with_builtin_cohere("builtin:cohere", "q", candidates)
    assert out.state == "applied"
    assert [(c.memory_key, c.rank_score) for c in out.ordered] == [("1", 0.8), ("0", None)]
    assert [id(c) for c in out.ordered] == [id(candidates[1]), id(candidates[0])]


def _stub_handler(
    monkeypatch, hits: list[Any], pools: list[int] | None = None, seen: list[str] | None = None
) -> None:
    """The handler over fixed fused `hits` in namespace "n", a reranker that reverses
    its candidates (their excerpts recorded in `seen`), and the legs' pool size recorded
    in `pools`."""
    seen = seen if seen is not None else []

    class _Embedder:
        model_name = "m"

        async def embed(self, text: str) -> list[float]:
            return [1.0]

    def _search(
        input: Any, embedder: Any, vec: Any, pool: int, dropped: Any, *, checked: Any, **_kw: Any
    ):
        assert checked is None
        if pools is not None:
            pools.append(pool)

        async def _run(namespaces: list[str]) -> list[tuple[str, list[Any]]]:
            return [("n", list(hits))]

        return _run

    async def _first(input: Any, namespaces: list[str], search: Any, **_kw: Any) -> Any:
        return await search(namespaces)

    async def _named(org: str, namespace: str, names: list[str]) -> list[str]:
        return ["n"]

    async def _reversed(**kw: Any) -> rerank_mod.RerankOutcome:
        seen.extend(c.content_excerpt for c in kw["candidates"])
        return _applied(list(reversed(kw["candidates"])))

    monkeypatch.setattr(ks, "get_embedder", _Embedder)
    monkeypatch.setattr(ks, "_namespaces_search", _search)
    monkeypatch.setattr(ks, "_search_private_first", _first)
    monkeypatch.setattr(ks, "readable_namespaces", _named)
    monkeypatch.setattr(rerank_mod, "rerank_outcome", _reversed)


@pytest.mark.asyncio
async def test_the_search_reads_a_rerank_pool_and_reports_the_reranker(monkeypatch) -> None:
    """The legs fetch the rerank head even when the page is smaller, the reranked order
    is the page, and `reranked_by` names the reranker."""
    from server.knowledge.app.search import ChunkHit

    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 4)
    pools: list[int] = []
    hits = [
        ChunkHit("n", f"{c}.md", 0, c, [], distance=0.1 * i, context=f"ctx {c}")
        for i, c in enumerate("abcd")
    ]
    seen: list[str] = []
    _stub_handler(monkeypatch, hits, pools, seen)
    out = await ks.handle_knowledge_search(
        _input(rerank="builtin:openai", top_k=2, namespaces=["n"], collapse_sections=False)
    )
    assert pools == [4]
    # each chunk's stored context reaches the reranker, joined by its namespace and key
    assert seen == ["ctx a\n\na", "ctx b\n\nb", "ctx c\n\nc", "ctx d\n\nd"]
    assert [h.source_uri for h in out.results] == ["d.md", "c.md"]
    assert out.reranked_by == "builtin:openai"
    assert out.coverage is not None
    assert out.coverage.legs[0].rerank == RerankLeg(endpoint="builtin:openai", state="applied")
    plain = await ks.handle_knowledge_search(
        _input(top_k=2, namespaces=["n"], collapse_sections=False)
    )
    assert pools[-1] == 0 and plain.reranked_by == ""  # no reranker: no head to fetch
    assert plain.coverage is not None and plain.coverage.legs[0].rerank is None
    assert [h.source_uri for h in plain.results] == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_a_marked_search_reranks_under_the_org_it_addresses(monkeypatch) -> None:
    """A search over a namespace holding a source renders as private work; its rerank
    still names the org the search addresses, the one builtin:local takes its turn under."""
    from server.core.diagnostics import codes_only
    from server.knowledge.app.search import ChunkHit
    from server.settings import catalog

    # the input names builtin:local, which it refuses where fastembed is missing
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    hits = [ChunkHit("n", f"{c}.md", 0, c, [], distance=0.1 * i) for i, c in enumerate("ab")]
    _stub_handler(monkeypatch, hits)
    calls: list[tuple[str, bool]] = []

    async def _record(**kw: Any) -> rerank_mod.RerankOutcome:
        calls.append((kw["org"], codes_only()))
        return _applied(list(reversed(kw["candidates"])))

    monkeypatch.setattr(rerank_mod, "rerank_outcome", _record)
    renderer = ks._SearchRenderer(
        input=_input(rerank="builtin:local", top_k=2, collapse_sections=False),
        embedder=ks.get_embedder(),
        query_vec=[1.0],
        endpoint="builtin:local",
        pool=30,
        skipped=[],
        marked=True,
        document_fields=False,
        fusion=DEFAULT_FUSION,
    )
    out = await renderer.render([("n", hits)], 0)
    assert calls == [("o", True)]
    assert [h.source_uri for h in out.results] == ["b.md", "a.md"]


@pytest.mark.asyncio
async def test_each_chunk_shows_its_own_namespaces_context(monkeypatch) -> None:
    """Two namespaces hold the same source URI under different contexts: each chunk is
    shown its own namespace's context."""
    from server.knowledge.app.search import ChunkHit

    seen: list[str] = []
    _stub_handler(monkeypatch, [], seen=seen)
    per_ns = [
        (ns, [ChunkHit(ns, "a.md", 0, f"text {ns}", [], distance=d, context=f"ctx {ns}")])
        for ns, d in (("n", 0.1), ("m", 0.2))
    ]

    def _search(
        input: Any, embedder: Any, vec: Any, pool: int, dropped: Any, *, checked: Any, **_kw: Any
    ):
        assert checked is None

        async def _run(namespaces: list[str]) -> list[tuple[str, list[Any]]]:
            return per_ns

        return _run

    async def _named(org: str, namespace: str, names: list[str]) -> list[str]:
        return ["n", "m"]

    monkeypatch.setattr(ks, "_namespaces_search", _search)
    monkeypatch.setattr(ks, "readable_namespaces", _named)
    await ks.handle_knowledge_search(
        _input(rerank="builtin:openai", namespaces=["n", "m"], collapse_sections=False)
    )
    assert sorted(seen) == ["ctx m\n\ntext m", "ctx n\n\ntext n"]


@pytest.mark.asyncio
async def test_sections_collapse_after_the_rerank_so_its_pick_represents_the_section(
    monkeypatch,
) -> None:
    from server.knowledge.app.search import ChunkHit

    monkeypatch.setattr(settings, "knowledge_search_rerank_top", 4)
    hits = [
        ChunkHit("n", "a.md", i, f"part {i}", [], distance=0.1 * i, section_path=("S",))
        for i in range(4)
    ]
    _stub_handler(monkeypatch, hits)
    out = await ks.handle_knowledge_search(_input(rerank="builtin:openai", namespaces=["n"]))
    # the reranker's first chunk of the section survives and folds the other three
    assert [(h.chunk_idx, h.siblings_folded) for h in out.results] == [(3, 3)]


@pytest.mark.asyncio
async def test_a_held_model_call_fails_the_search_instead_of_keeping_the_fused_order(
    monkeypatch,
) -> None:
    from server.llm import customer

    async def _held(**kw: Any) -> rerank_mod.RerankOutcome:
        raise customer.HOLDS[0]("held")

    from server.knowledge.app.search import ChunkHit

    hits = [ChunkHit("n", f"{c}.md", 0, c, [], distance=0.1) for c in "ab"]
    _stub_handler(monkeypatch, hits)
    monkeypatch.setattr(rerank_mod, "rerank_outcome", _held)
    with pytest.raises(customer.HOLDS):
        await ks.handle_knowledge_search(_input(rerank="builtin:openai", namespaces=["n"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [[], "busy", {"results": "x"}, {"results": []}, {"results": [{"index": 9}]}],
    ids=["list", "str", "field", "empty", "out_of_range"],
)
async def test_a_cohere_reply_naming_no_candidate_keeps_the_input_order(
    monkeypatch, payload
) -> None:
    import httpx

    from server.core import provider_keys

    async def _post(url: str, body: Any, headers: Any, read_s: Any = None) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(provider_keys, "rerank_key", lambda name: "key")
    monkeypatch.setattr(rerank_mod, "_post", _post)
    candidates = [rerank_mod.RerankCandidate(str(i), "", "v", "document", 1.0) for i in range(2)]
    out = await rerank_mod._rerank_with_builtin_cohere("builtin:cohere", "q", candidates)
    assert out.ordered is candidates and (out.state, out.reason) == ("skipped", "error")

"""A model call made under private work (`server.core.diagnostics.private_work`), the
scope a knowledge.search or search.query runs in once a namespace it searches holds an
active mirrored source, is authorized and attributed against the org its request was
admitted for, as outside it: a switched-off org's rerank, chat or embedding is refused,
a metered call names its customer, and a call carrying a mirror's text to an insecure
endpoint is held. That work's logs and spans still name no org, and no model cache
keeps what it embeds."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import server.embedding._cache as ec
from server.auth import directory as directory_mod
from server.clients import _http
from server.core import naming, provider_keys
from server.core.diagnostics import private_work
from server.embedding import local_rerank
from server.llm import customer
from server.llm import endpoint_posture as ep
from server.memory.app import rerank as R
from server.observability import genai
from server.settings import catalog, settings
from tests.unit.switch_state import switch_off
from tests.unit.test_endpoint_posture import MIRROR, ORG, _Directory
from tests.unit.test_model_cache_per_org import _CH, _settle
from tests.unit.test_model_client_posture import _hit

OFF = "off"  # an org whose admin switched its model calls off


def _admitted(org: str) -> None:
    """The identity the transport records for a search.query call it admitted."""
    genai.set_identity(org=org, namespace="team", user_id="ada", operation="search.query")


def _scope(private: bool) -> AbstractContextManager[None]:
    return private_work() if private else nullcontext()


def _candidates() -> list[R.RerankCandidate]:
    return [R.RerankCandidate(f"k{i}", "team", f"text {i}", "semantic", 0.5) for i in range(2)]


@pytest.fixture
def rerankers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str]]]:
    """What reached a reranker: the local cross-encoder's inference, and each post to
    Cohere or to an operator's endpoint with its headers."""
    done: list[tuple[str, dict[str, str]]] = []

    async def post(url: str, body: Any, headers: dict[str, str]) -> Any:
        done.append((url, headers))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"results": []})

    class _Scorer:
        async def scores(self, query: str, passages: list[str], budget: float, **kw: Any) -> Any:
            done.append(("local inference", {}))
            return [0.0] * len(passages)

    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    monkeypatch.setattr(local_rerank, "reranker", lambda alias: _Scorer())
    monkeypatch.setattr(provider_keys, "rerank_key", lambda name: "k")
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "https://rerank.example/v1"}')
    monkeypatch.setattr(R, "_post", post)
    return done


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("endpoint", ["builtin:local", "builtin:cohere", "lab"])
async def test_a_switched_off_orgs_rerank_is_refused_under_private_work_too(
    rerankers: list[Any], endpoint: str, private: bool
) -> None:
    switch_off(OFF)
    _admitted(OFF)
    with _scope(private), pytest.raises(customer.ModelCallsDisabled):
        await R.rerank(endpoint=endpoint, prompt_template="", query="q", candidates=_candidates())
    assert rerankers == []


@pytest.mark.parametrize("private", [False, True])
def test_a_switched_off_orgs_chat_is_refused_under_private_work_too(
    monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    from server.llm import openai as chat_mod

    sent: list[str] = []

    class _Wire:
        async def post(self, url: str, **kw: Any) -> httpx.Response:
            sent.append(url)
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(chat_mod, "_http_client", lambda: _Wire())
    switch_off(OFF)
    _admitted(OFF)

    async def chat() -> None:
        with _scope(private):
            await chat_mod.OpenAILLMClient(model="gpt-4o-mini", api_key="k").complete("s", "u")

    with pytest.raises(customer.ModelCallsDisabled):
        asyncio.run(chat())
    assert sent == []


@pytest.fixture
def shared_tier(monkeypatch: pytest.MonkeyPatch) -> _CH:
    """The embedding cache's shared table, on, with the process tier empty."""
    import server.core.ch as ch_mod

    fake = _CH()
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "embedding_cache_shared", True)
    monkeypatch.setattr(settings, "embedding_cache_shared_max_chars", 2000)
    ec._cache.clear()
    return fake


async def test_an_embedding_under_private_work_is_refused_when_switched_off_and_kept_nowhere(
    shared_tier: _CH,
) -> None:
    fetched: list[str] = []

    async def fetch(text: str) -> list[float]:
        fetched.append(text)
        return [1.0, 0.0]

    switch_off(OFF)
    _admitted(OFF)
    with private_work(), pytest.raises(customer.ModelCallsDisabled):
        await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    assert fetched == []
    # An org whose calls go on is embedded, and its vector is cached in neither tier: a
    # later hit, or a row of the shared table, would carry what a mirror holds.
    _admitted(ORG)
    with private_work():
        _, hit = await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    await _settle()
    assert hit is False and fetched == ["a mirrored passage"]
    assert shared_tier.rows == {} and len(ec._cache) == 0
    _, hit = await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    assert hit is False and len(fetched) == 2


@pytest.fixture
def metered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "inference_customer_header", "X-Customer")
    monkeypatch.setattr(settings, "inference_feature_header", "X-Feature")


@pytest.mark.parametrize("private", [False, True])
async def test_a_metered_call_under_private_work_names_its_customer(
    rerankers: list[Any], metered: None, private: bool
) -> None:
    _admitted(ORG)
    with _scope(private):
        await R.rerank(
            endpoint="builtin:cohere", prompt_template="", query="q", candidates=_candidates()
        )
        assert customer.attribution() == customer.Attribution(ORG, "team", "", "ada")
    [(_, headers)] = rerankers
    assert (headers["X-Customer"], headers["X-Feature"]) == (ORG, "search.query")


def _plain_search(monkeypatch: pytest.MonkeyPatch, org: str, *, marked: bool) -> Any:
    """A knowledge.search of `org`'s `team` over two ordinary documents, reranked by
    Cohere, its query embedded by the fake embedder (which checks the call's customer).
    `marked` is the plan `source_access.prepare` binds when a searched namespace holds an
    active mirrored source, whatever the hits: the whole search then runs under private
    work (`run_checked_search`)."""
    from server.embedding.fake import FakeNGramEmbedder
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search as app
    from server.knowledge.app import source_access, source_search_passes
    from server.knowledge.app.search import ChunkHit
    from server.observability import degradations

    hits = [("team", [ChunkHit("team", f"doc:{n}", 0, n, [], 0.1, score=0.9) for n in "ab"])]
    proofs = SimpleNamespace(mirrored=False)
    monkeypatch.setattr(
        source_search_passes, "SearchPasses", lambda _plan: SimpleNamespace(proofs=proofs)
    )
    monkeypatch.setattr(app, "get_embedder", lambda: FakeNGramEmbedder(dim=8))
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "builtin:cohere")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_marked", AsyncMock(return_value=(hits, hits, 0)))
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=hits))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(
        app.hit_marks, "read", AsyncMock(return_value=app.hit_marks.ServedPage({}, {}))
    )
    degradations.begin()
    genai.set_identity(org=org, namespace="team", user_id="ada", operation="knowledge.search")
    request = app.SearchRequest(
        KnowledgeSearchInput(org=org, namespace="team", query="q"), ("team",), ()
    )
    return app.run_checked_search(request, source_access.ReadPlan(org, marked=marked))


@pytest.mark.parametrize("marked", [False, True])
async def test_a_knowledge_search_beside_a_mirrored_source_is_refused_when_switched_off(
    monkeypatch: pytest.MonkeyPatch, rerankers: list[Any], marked: bool
) -> None:
    switch_off(OFF)
    with pytest.raises(customer.ModelCallsDisabled):
        await _plain_search(monkeypatch, OFF, marked=marked)
    assert rerankers == []


@pytest.mark.parametrize("marked", [False, True])
async def test_a_metered_knowledge_search_beside_a_mirrored_source_names_its_customer(
    monkeypatch: pytest.MonkeyPatch, rerankers: list[Any], metered: None, marked: bool
) -> None:
    checked = await _plain_search(monkeypatch, ORG, marked=marked)
    assert [h.source_uri for h in checked.output.results] == ["doc:a", "doc:b"]
    [(_, headers)] = rerankers
    assert (headers["X-Customer"], headers["X-Feature"]) == (ORG, "knowledge.search")


@pytest.fixture
def plain_http_reranker(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """A keyless operator reranker at a plain-HTTP host, on the model client: what
    reached its wire."""
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory())  # type: ignore[arg-type]
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ranked": []})

    def client() -> httpx.AsyncClient:
        return _http._build(
            transport=httpx.MockTransport(answer), event_hooks={"request": [_http._on_request]}
        )

    monkeypatch.setattr(_http, "get_model_client", client)
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "http://rerank.example/v1"}')
    yield seen
    directory_mod.use_directory(kept)


@pytest.mark.parametrize("private", [False, True])
async def test_a_rerank_carrying_a_mirrors_text_is_held_from_an_insecure_endpoint(
    plain_http_reranker: list[httpx.Request], private: bool
) -> None:
    """search.query's knowledge rerank runs under private work once it reads a mirror."""
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    mirrored = [_hit("team"), _hit("team", stored_in=MIRROR)]
    with _scope(private):
        assert await _rerank("lab", "q", mirrored, 2) == (mirrored, False)
    assert plain_http_reranker == []


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        trace,
        "get_tracer",
        lambda name, *args, tracer_provider=None, **kwargs: provider.get_tracer(
            name, *args, **kwargs
        ),
    )
    yield exporter
    provider.shutdown()


async def test_private_work_logs_and_spans_still_name_no_org(
    plain_http_reranker: list[httpx.Request],
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    with caplog.at_level(logging.WARNING, logger=ep.__name__):
        with private_work():
            assert (genai.request_org(), genai.request_identity()) == ("", {})
            await _rerank("lab", "q", [_hit("team", stored_in=MIRROR)], 1)  # held
        assert spans.get_finished_spans() == ()
        assert ORG not in caplog.text and MIRROR not in caplog.text
        # The same hold outside private work is traced, and logged naming the org.
        other = naming.new_mirror_name()
        await _rerank("lab", "q", [_hit("team", stored_in=other)], 1)
    assert f"a call for {ORG}/team carrying text of {ORG}/{other} " in caplog.text
    assert [s.name for s in spans.get_finished_spans()] == ["rerank.http"]
    assert plain_http_reranker == []

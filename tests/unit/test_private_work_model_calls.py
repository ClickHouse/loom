"""A model call made under private work (`server.core.diagnostics.private_work`), the
scope a knowledge.search or search.query runs in once a namespace it searches holds an
active mirrored source, is authorized and attributed against the org its request was
admitted for, as outside it: a switched-off org's rerank, chat or embedding is refused,
a metered call names its customer, and a call carrying a mirror's text to an insecure
endpoint is held. That work's logs and spans still name no org, and no model cache
keeps what it embeds."""

from __future__ import annotations

import dataclasses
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
from server.core import provider_keys
from server.core.diagnostics import private_work, public_log
from server.core.errors import ModelEndpointInsecure
from server.embedding import local_rerank
from server.llm import customer
from server.llm import endpoint_posture as ep
from server.memory.app import rerank as R
from server.observability import degradations, genai
from server.settings import catalog, settings
from tests.unit.switch_state import switch_off
from tests.unit.test_endpoint_posture import MIRROR, ORG, _Directory
from tests.unit.test_model_cache_per_org import _CH, _settle
from tests.unit.test_model_call_identity import directory  # noqa: F401
from tests.unit.test_model_client_posture import _hit
from tests.unit.test_observability_egress import _not_public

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
async def test_a_switched_off_orgs_chat_is_refused_under_private_work_too(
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
    with _scope(private), pytest.raises(customer.ModelCallsDisabled):
        await chat_mod.OpenAILLMClient(model="gpt-4o-mini", api_key="k").complete("s", "u")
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


def _plain_search(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    *,
    marked: bool,
    namespace: str = "team",
    embedder: Any = None,
) -> Any:
    """A knowledge.search of `org`'s `namespace` over two ordinary documents, reranked by
    Cohere, its query embedded by `embedder`, by default the fake embedder (which checks
    the call's customer).
    `marked` is the plan `source_access.prepare` binds when a searched namespace holds an
    active mirrored source, whatever the hits: the whole search then runs under private
    work (`run_checked_search`)."""
    from server.embedding.fake import FakeNGramEmbedder
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search as app
    from server.knowledge.app import source_access, source_search_passes
    from server.knowledge.app.search import ChunkHit
    from server.observability import degradations

    hits = [(namespace, [ChunkHit(namespace, f"doc:{n}", 0, n, [], 0.1, score=0.9) for n in "ab"])]
    proofs = SimpleNamespace(mirrored=False)
    monkeypatch.setattr(
        source_search_passes, "SearchPasses", lambda _plan: SimpleNamespace(proofs=proofs)
    )
    monkeypatch.setattr(app, "get_embedder", lambda: embedder or FakeNGramEmbedder(dim=8))
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "builtin:cohere")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_marked", AsyncMock(return_value=(hits, hits, 0)))
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=hits))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(
        app.hit_marks, "read", AsyncMock(return_value=app.hit_marks.ServedPage({}, {}))
    )
    degradations.begin()
    genai.set_identity(org=org, namespace=namespace, user_id="ada", operation="knowledge.search")
    request = app.SearchRequest(
        KnowledgeSearchInput(org=org, namespace=namespace, query="q"), (namespace,), ()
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


@pytest.mark.parametrize("private", [False, True])
async def test_identity_headers_reach_the_gateway_under_private_work(
    directory: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    private: bool,
) -> None:
    """LOOM_INFERENCE_IDENTITY_HEADERS_JSON names the token's person, the org, the
    namespace and the user on the request a rerank sends through the model client."""
    from tests.unit.model_client import through_the_model_client
    from tests.unit.test_model_call_identity import _as

    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", '{"gateway.example": "t"}')
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"gw": "https://gateway.example/r"}')
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ranked": []})

    client = through_the_model_client(monkeypatch)
    monkeypatch.setattr(client, "_transport", httpx.MockTransport(answer))
    _as("sso-alice", service=False, namespace="ns", user_id="end-user-1")
    with _scope(private):
        await R.rerank(endpoint="gw", prompt_template="", query="q", candidates=_candidates())
    [request] = seen
    sent = {k: request.headers.get(k) for k in ("X-Actor", "X-Org", "X-Namespace", "X-User")}
    assert sent == {
        "X-Actor": "alice@example.com",
        "X-Org": ORG,
        "X-Namespace": "ns",
        "X-User": "end-user-1",
    }


@pytest.mark.parametrize("marked", [False, True])
async def test_a_search_query_section_beside_a_mirrored_source_is_refused_when_switched_off(
    monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """`search_sections` runs every section under private work when its knowledge plan is
    marked: a section's model call (here the query embedding) is still the org's."""
    from server.core.read_envelope import LegCoverage
    from server.embedding.fake import FakeNGramEmbedder
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.app.loom_search import fanout, sections
    from tests.unit._search_plan import NO_DEADLINE
    from tests.unit.test_search_sections import _plan

    outcomes: list[str] = []

    class _Embeds:
        name = "memory"

        def applies(self, plan: sections.SearchPlan) -> LegCoverage | None:
            return None

        async def run(self, plan: sections.SearchPlan) -> sections.SectionResult:
            try:
                await FakeNGramEmbedder(dim=8).embed(plan.query)
                outcomes.append("embedded")
            except customer.ModelCallsDisabled:
                outcomes.append("refused")
            # Served as skipped: only the call's outcome is read.
            return sections.SectionResult(
                "memory", {}, LegCoverage(leg="memory", state="skipped", reason="filtered_out")
            )

    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_Embeds())
    switch_off(ORG)
    genai.set_identity(org=ORG, namespace="home", operation="search.query")
    plan = dataclasses.replace(
        _plan("memory"), knowledge=("knowledge", ReadPlan(ORG, marked=marked))
    )
    await fanout.search_sections(plan, NO_DEADLINE)
    assert outcomes == ["refused"]


@pytest.fixture
def plain_http_wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """A keyless operator reranker at a plain-HTTP host, on the model client, with
    namespace `secret` of ORG restricted: what reached the client's wire."""
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory(frozenset({"secret"})))  # type: ignore[arg-type]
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
    plain_http_wire: list[httpx.Request], private: bool
) -> None:
    """search.query's knowledge rerank runs under private work once it reads a mirror."""
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    mirrored = [_hit("team"), _hit("team", stored_in=MIRROR)]
    with _scope(private):
        assert await _rerank("lab", "q", mirrored, 2) == (mirrored, False)
    assert plain_http_wire == []


class _WireEmbedder:
    """An embedder reached keyless over plain HTTP through the model client."""

    model_name = "wire"

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        url = "http://emb.example/v1/embeddings"
        await _http.get_model_client().post(url, json={"input": texts})
        return [[1.0, 0.0] for _ in texts]

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("stored", ["mirror", "restricted"])
async def test_span_narrowing_of_a_mirrors_or_restricted_hit_is_held_from_an_insecure_embedder(
    plain_http_wire: list[httpx.Request], stored: str, private: bool
) -> None:
    """knowledge.search with `narrow_spans` embeds the sentence windows of its hits. The
    request is for `team`: a hit a mirror stores, or one of restricted `secret` (a search
    across namespaces), is judged by where it is stored."""
    from server.knowledge.app.knowledge_search import _narrow_spans

    _admitted(ORG)
    held = _hit("team", stored_in=MIRROR) if stored == "mirror" else _hit("secret")
    ordinary = _hit("team")
    for hit in (held, ordinary):
        hit.content = "One fact here. Two facts here. Three facts here."
    with _scope(private), degradations.scoped() as notes:
        await _narrow_spans(_WireEmbedder(), [1.0, 0.0], [held])
        assert plain_http_wire == [] and not held.span  # held: the chunk is kept
        assert [n.split(" (")[0] for n in notes] == ["knowledge: spans_unnarrowed"]
        await _narrow_spans(_WireEmbedder(), [1.0, 0.0], [ordinary])
    assert len(plain_http_wire) == 1 and ordinary.span


@pytest.mark.parametrize("marked", [False, True])
async def test_a_query_embedding_for_a_restricted_namespace_is_held_from_an_insecure_embedder(
    monkeypatch: pytest.MonkeyPatch, plain_http_wire: list[httpx.Request], marked: bool
) -> None:
    """A knowledge.search of restricted `secret` embeds its query for that namespace, marked
    or not: held from a keyless plain-HTTP embedder, it answers 503 and sends nothing."""
    search = _plain_search(
        monkeypatch, ORG, marked=marked, namespace="secret", embedder=_WireEmbedder()
    )
    with pytest.raises(ModelEndpointInsecure) as held:
        await search
    assert held.value.status_code == 503
    assert plain_http_wire == []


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


@pytest.mark.parametrize("kind", ["private_work", "mirror_marked_owner"])
async def test_a_hold_while_diagnostics_are_not_public_names_no_org_or_slot(
    plain_http_wire: list[httpx.Request],
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    with caplog.at_level(logging.WARNING, logger=ep.__name__):
        with _not_public(kind):
            assert genai.admitted_org() == ORG
            assert genai.cache_org() == ("" if kind == "private_work" else ORG)
            await _rerank("lab", "q", [_hit("team", stored_in=MIRROR)], 1)  # held
        traced_before = [s.name for s in spans.get_finished_spans()]
        assert ORG not in caplog.text and MIRROR not in caplog.text
        # The same hold under an ordinary request is logged naming the org: the first used
        # up no minute of its log line.
        await _rerank("lab", "q", [_hit("team", stored_in=MIRROR)], 1)
    assert f"a call for {ORG}/team carrying text of {ORG}/{MIRROR} " in caplog.text
    assert plain_http_wire == []
    if kind == "private_work":  # private work opens no span
        assert traced_before == []
        assert [s.name for s in spans.get_finished_spans()] == ["rerank.http"]

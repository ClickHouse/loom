"""Verifying an org's route (`server.identity.app.embedding_route_verify`): short and long
canaries on the query and document paths and a batch of long canaries go to the endpoint,
and each vector must reach `embedding_route_min_cosine` against the deployment's."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.clients import embedding_route as transport
from server.core.token_counter import fit_text
from server.embedding import routed
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.fake import FakeNGramEmbedder
from server.identity.app import embedding_route_verify as verification
from server.llm.embedding_route import Route

SPACE = "space-a"


def _route() -> Route:
    return Route(
        org="acme",
        base_url="https://embed.acme.example/v1",
        key="k",
        key_lost=False,
        fallback=False,
        concurrency=4,
        spaces=frozenset(),
        generation=1,
        held=False,
        admitted_host="",
        admitted_private=False,
        admitted_ranges=(),
    )


class _Endpoint:
    """Answers as the deployment's model would, or as `wrong` says."""

    def __init__(self, embedder: FakeNGramEmbedder) -> None:
        self.embedder = embedder
        self.requests: list[list[str]] = []
        self.wrong = ""

    async def post(self, call: transport.Call, texts: list[str]) -> tuple[list[list[float]], int]:
        self.requests.append(texts)
        if self.wrong == "refuse_big" and len(texts) > 8:
            raise transport.RouteFailure("answered HTTP 413")
        if self.wrong == "truncate":
            return [self.embedder._embed_raw(t[:200]) for t in texts], 0
        if self.wrong == "half":  # reads half the deployment's limit
            half = self.embedder.max_input_tokens // 2
            return [self.embedder._embed_raw(fit_text(t, self.embedder, half)[0]) for t in texts], 0
        return [self.embedder._embed_raw(t) for t in texts], 0


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Endpoint]:
    embedder = FakeNGramEmbedder(dim=384, space=SPACE)
    fake = _Endpoint(embedder)
    monkeypatch.setattr(routed.transport, "post", fake.post)
    verification._references.clear()
    yield fake
    verification._references.clear()


def _verify(endpoint: _Endpoint) -> str:
    return asyncio.run(verification.verify(_route(), endpoint.embedder, SPACE))


def test_an_endpoint_serving_the_deployments_model_passes(endpoint) -> None:
    assert _verify(endpoint) == ""
    sizes = sorted(len(r) for r in endpoint.requests)
    # Two query canaries alone, the two document canaries, then the batch in one request.
    assert sizes == [1, 1, 2, transport.route_inputs(384)]


def test_the_batch_goes_out_in_the_requests_a_routed_call_sends(monkeypatch) -> None:
    compatible = CompatibleEmbedder(
        model="embed-model",
        dim=768,
        base_url="https://embed.example/v1",
        api_key="",
        max_input_tokens=512,
        space=SPACE,
    )
    endpoint = _Endpoint(FakeNGramEmbedder(dim=768, space=SPACE))
    monkeypatch.setattr(routed.transport, "post", endpoint.post)

    async def deployment(texts: list[str]) -> list[list[float]]:
        return [endpoint.embedder._embed_raw(t) for t in texts]

    monkeypatch.setattr(compatible, "_request", deployment)
    verification._references.clear()
    try:
        assert asyncio.run(verification.verify(_route(), compatible, SPACE)) == ""
    finally:
        verification._references.clear()
    # route_inputs(768) is 128 canaries, in a compatible deployment's requests of 32.
    assert transport.route_inputs(768) == 128
    assert sorted(len(r) for r in endpoint.requests) == [1, 1, 2, 32, 32, 32, 32]


def test_an_endpoint_that_truncates_the_long_canary_fails(endpoint) -> None:
    endpoint.wrong = "truncate"
    why = _verify(endpoint)
    assert "long canary reached cosine" in why


def test_an_endpoint_whose_batch_bound_is_lower_fails_on_the_full_request(endpoint) -> None:
    endpoint.wrong = "refuse_big"
    assert _verify(endpoint) == "the endpoint answered HTTP 413"


def test_an_endpoint_that_reads_half_the_deployments_limit_fails(endpoint) -> None:
    endpoint.wrong = "half"
    assert "long canary reached cosine" in _verify(endpoint)


def test_the_document_canary_changes_subject_about_half_way(endpoint) -> None:
    _raw, document = asyncio.run(verification._canaries(endpoint.embedder))
    first, _, rest = document.partition("A compiler")
    assert "river delta" in first and rest
    limit = endpoint.embedder.max_input_tokens
    assert limit // 3 < endpoint.embedder.count_tokens(first) < 2 * limit // 3


def test_the_long_canary_reaches_past_the_deployments_limit(endpoint) -> None:
    raw, document = asyncio.run(verification._canaries(endpoint.embedder))
    count = endpoint.embedder.count_tokens
    assert count(raw) > endpoint.embedder.max_input_tokens
    assert count(document) <= endpoint.embedder.max_input_tokens


def test_the_deployments_vectors_are_read_once_a_space(endpoint, monkeypatch) -> None:
    calls: list[Any] = []
    real = verification._vectors

    async def counted(*args: Any) -> Any:
        calls.append(args)
        return await real(*args)

    monkeypatch.setattr(verification, "_vectors", counted)
    _verify(endpoint)
    _verify(endpoint)
    # Each verification reads the endpoint's canaries; the deployment's are read once.
    assert len(calls) == 3

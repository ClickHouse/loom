"""The content embedder under the Postgres authority
(docs/architecture/content-shards.md#the-content-embedder) against an OpenAI-compatible
endpoint of the test's own that batches its callers (tests/integration/_batching_embedder.py).
With the endpoint answering 503, or answering as another model than the one sent, a query
embed and a batch embed answer PROVIDER_UNAVAILABLE and nothing is cached: once it is back,
the same text reaches it. A query of a namespace still serving the previous model goes to
the previous model's endpoint alone. How a content search and the writer behave during
such an outage is the content pipeline's to test. Content namespaces embed under the
Postgres authority only, so a ClickHouse-only run skips."""

from __future__ import annotations

import uuid

import pytest

from server.core.errors import ProviderUnavailableError
from tests.integration import _batching_embedder, _in_process
from tests.integration._resources import unique_org


async def test_an_endpoint_answering_503_is_provider_unavailable_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients import _retry
    from server.core import pg
    from server.embedding import _cache
    from server.embedding import content as content_embedding
    from server.observability import genai
    from server.settings import settings

    pg.enabled() or pytest.skip("content namespaces embed under the Postgres authority")
    # The stub's 503 asks for a retry a second later: within 2.5 s a call sends at most two
    # retries, under the process's floor of three a minute, and ends on its deadline.
    monkeypatch.setattr(settings, "embedding_retry_total_s", 2.5)
    text = f"who owns billing {uuid.uuid4().hex}"
    # A request's call for an org of its own, which the cache scopes by.
    genai.set_identity(org=unique_org("content-embedder"), namespace="docs", operation="search")
    async with _batching_embedder.serving() as stub, _in_process.stores():
        _batching_embedder.configure(monkeypatch, stub)
        embedder = content_embedding.content_embedder(settings.content_model())
        stub.status = 503
        # Each call from a fresh retry share: past the process's share, the same outage
        # answers RETRY_BUDGET_EXHAUSTED, PROVIDER_UNAVAILABLE's kind, and sends no retry.
        _retry.reset()
        with pytest.raises(ProviderUnavailableError) as query:
            await embedder.embed(text)
        _retry.reset()
        with pytest.raises(ProviderUnavailableError) as batch:
            await embedder.embed_many([text, "a second chunk"])
        assert query.value.code == batch.value.code == "PROVIDER_UNAVAILABLE"
        # Each call's retries reached the endpoint, each with the key; no pass ran.
        assert len(stub.keys) > 2 and set(stub.keys) == {f"Bearer {_batching_embedder.KEY}"}
        assert stub.passes == []
        stub.status = 200
        assert await embedder.embed(text) == _batching_embedder.vector(text)
        assert _cache.last_tier() == "miss" and stub.passes == [[text]]


async def test_an_endpoint_serving_another_model_is_provider_unavailable_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint rolled to other weights answers the configured name with its own: no
    vector of it is returned or cached under the configured model, and once the endpoint
    serves that model again, the same text reaches it."""
    from server.core import pg
    from server.embedding import _cache
    from server.embedding import content as content_embedding
    from server.observability import genai
    from server.settings import settings

    pg.enabled() or pytest.skip("content namespaces embed under the Postgres authority")
    text = f"who owns billing {uuid.uuid4().hex}"
    genai.set_identity(org=unique_org("content-embedder"), namespace="docs", operation="search")
    async with _batching_embedder.serving() as stub, _in_process.stores():
        _batching_embedder.configure(monkeypatch, stub)
        embedder = content_embedding.content_embedder(settings.content_model())
        stub.model = "test/embed-1024@rev2"
        with pytest.raises(ProviderUnavailableError) as query:
            await embedder.embed(text)
        with pytest.raises(ProviderUnavailableError) as batch:
            await embedder.embed_many([text, "a second chunk"])
        assert query.value.code == batch.value.code == "PROVIDER_UNAVAILABLE"
        assert stub.passes == [[text], [text, "a second chunk"]]
        stub.model = _batching_embedder.MODEL
        assert await embedder.embed(text) == _batching_embedder.vector(text)
        assert _cache.last_tier() == "miss" and stub.passes[-1] == [text]


async def test_a_query_of_the_previous_model_reaches_its_endpoint_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the endpoint moved to a new model, a namespace still serving the old one
    searches with it at the previous model's endpoint, with the key, while a namespace on
    the new model reaches the new endpoint."""
    from server.core import pg
    from server.embedding import content as content_embedding
    from server.llm.embedding_route import Reads
    from server.observability import genai
    from server.settings import settings

    pg.enabled() or pytest.skip("content namespaces embed under the Postgres authority")
    old = "test/embed-1024@old"
    text = f"who owns billing {uuid.uuid4().hex}"
    org = unique_org("content-embedder")
    genai.set_identity(org=org, namespace="docs", operation="search")
    reads = Reads.of(org, ("docs",))
    async with (
        _batching_embedder.serving() as current,
        _batching_embedder.serving() as previous,
        _in_process.stores(),
    ):
        _batching_embedder.configure(monkeypatch, current)
        previous.model = old
        monkeypatch.setattr(settings, "content_embedding_previous_model", old)
        monkeypatch.setattr(settings, "content_embedding_previous_base_url", previous.url)
        _, documents = await content_embedding.query_vectors(text, old, reads=reads)
        assert documents == _batching_embedder.vector(text)
        assert (previous.passes, current.passes) == ([[text]], [])
        assert previous.keys == [f"Bearer {_batching_embedder.KEY}"]
        _, documents = await content_embedding.query_vectors(
            text, _batching_embedder.MODEL, reads=reads
        )
        assert documents == _batching_embedder.vector(text)
        assert (previous.passes, current.passes) == ([[text]], [[text]])

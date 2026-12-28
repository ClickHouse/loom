"""The content embedder under the Postgres authority (design §2.3, §5.4): the content
endpoint settings validate as the embedding ones do and, empty, leave content on the
embedding provider's prefix; a self-hosted model named in `content_embedding_model` goes to
`content_embedding_base_url`; a memory-and-document query with one sends both embeds at once
and counts their waits as provider time once; and the compatible client logs no input."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from server.core import request_work
from server.core.errors import ProviderUnavailableError
from server.embedding import compatible
from server.embedding import content as content_embedding
from server.embedding._provider import EmbedderInputTooLarge, MalformedEmbedding
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.prefix import PrefixEmbedder
from server.settings import Settings, settings
from tests.unit.clock_fake import ManualClock

MODEL = "open-weights/embed-1024"
ROOT = "https://content-embedder.example/v1"


@pytest.fixture
def self_hosted(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_provider", "compatible")
    monkeypatch.setattr(settings, "content_embedding_base_url", ROOT)
    monkeypatch.setattr(settings, "content_embedding_model", MODEL)
    monkeypatch.setenv("LOOM_CONTENT_EMBEDDING_API_KEY", "content-test-key")
    return monkeypatch


def _answer(texts: list[str]) -> httpx.Response:
    data = [{"index": i, "embedding": [1.0] + [0.0] * 1023} for i in range(len(texts))]
    return httpx.Response(200, json={"data": data, "usage": {"total_tokens": len(texts)}})


def _client(monkeypatch: pytest.MonkeyPatch, handler: object) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    return client


# -- the settings ------------------------------------------------------------------------------


def test_the_content_provider_is_case_folded_and_names_only_an_endpoint() -> None:
    folded = Settings(_env_file=None, content_embedding_provider="Compatible")  # type: ignore[call-arg, arg-type]
    assert folded.content_embedding_provider == "compatible"
    for refused in ("openai", "local", "fake"):
        with pytest.raises(ValidationError, match="content_embedding_provider"):
            Settings(_env_file=None, content_embedding_provider=refused)  # type: ignore[call-arg, arg-type]


def test_a_required_gateway_refuses_a_content_endpoint_off_it() -> None:
    gated = {
        "inference_gateway_required": True,
        "inference_gateway_hosts": "gw.example",
        "openai_base_url": "https://gw.example/v1",
        "anthropic_base_url": "https://gw.example",
    }
    with pytest.raises(ValidationError, match="LOOM_CONTENT_EMBEDDING_BASE_URL at a host"):
        Settings(_env_file=None, content_embedding_base_url=ROOT, **gated)  # type: ignore[call-arg, arg-type]
    on = Settings(_env_file=None, content_embedding_base_url="https://gw.example/v1", **gated)  # type: ignore[call-arg, arg-type]
    assert on.content_embedding_base_url == "https://gw.example/v1"


def test_the_outbound_host_check_lists_the_content_endpoint() -> None:
    from server.settings import ENDPOINT_SETTINGS

    assert "content_embedding_base_url" in ENDPOINT_SETTINGS


def test_empty_content_settings_embed_with_the_embedding_provider_at_the_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = FakeNGramEmbedder(dim=3072)
    monkeypatch.setattr(settings, "embedding_model", served.model_name)
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_provider", "")
    monkeypatch.setattr(settings, "content_embedding_base_url", "")
    monkeypatch.setattr(settings, "content_embedding_model", "")
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    embedder = content_embedding.content_embedder(settings.content_model())
    assert isinstance(embedder, PrefixEmbedder)
    assert embedder.base is served and embedder.dim == 1024


@pytest.mark.parametrize(
    ("provider", "url", "model", "refusal"),
    [
        ("compatible", ROOT, "", "names the model the endpoint serves"),
        ("compatible", ROOT, "prefix:1024:text-embedding-3-large", "names the model"),
        ("compatible", "", MODEL, "needs LOOM_CONTENT_EMBEDDING_BASE_URL"),
        ("", ROOT, "", "LOOM_CONTENT_EMBEDDING_PROVIDER is empty"),
        ("", "", MODEL, "under LOOM_CONTENT_EMBEDDING_PROVIDER=compatible"),
    ],
)
def test_content_settings_that_name_no_embedder_are_refused(
    self_hosted: pytest.MonkeyPatch, provider: str, url: str, model: str, refusal: str
) -> None:
    self_hosted.setattr(settings, "content_embedding_provider", provider)
    self_hosted.setattr(settings, "content_embedding_base_url", url)
    self_hosted.setattr(settings, "content_embedding_model", model)
    with pytest.raises(ValueError, match=refusal):
        settings.content_model()


def test_a_content_endpoint_url_with_credentials_is_refused(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    self_hosted.setattr(settings, "content_embedding_base_url", "https://u:p@embedder.example/v1")
    with pytest.raises(ValueError, match="without credentials"):
        content_embedding.content_embedder(MODEL)


# -- the self-hosted model ---------------------------------------------------------------------


async def test_a_self_hosted_model_is_sent_to_the_content_endpoint(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((str(request.url), request.headers["authorization"], body))
        return _answer(body["input"])

    async with _client(self_hosted, handler):
        embedder = content_embedding.content_embedder(MODEL)
        assert settings.content_model() == MODEL
        assert (embedder.model_name, embedder.dim) == (MODEL, 1024)
        vectors = await embedder.embed_many(["first chunk", "second chunk"])
    assert [len(v) for v in vectors] == [1024, 1024]
    ((url, key, body),) = sent
    assert url == f"{ROOT}/embeddings" and key == "Bearer content-test-key"
    assert body == {
        "model": MODEL,
        "input": ["first chunk", "second chunk"],
        "encoding_format": "float",
    }


async def test_a_memory_and_document_query_sends_both_embeds_at_once_and_counts_one_wait(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """Each embed waits until the other has started, so they run at once or not at all; on
    the fake clock both start at 0 and end at 0.25 s, and the request's provider wait is
    their union, 250 ms, apart from Loom's own time."""
    clock = ManualClock()
    self_hosted.setattr(request_work, "time", SimpleNamespace(perf_counter=clock))
    started: list[str] = []
    both = asyncio.Event()

    async def arrive(who: str) -> None:
        started.append(who)
        if len(started) == 2:
            clock.advance(0.25)  # the providers' answer time, shared by both calls
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)

    class Provider:
        """The served provider client: its call counts as a provider wait, as theirs do."""

        model_name, dim, max_input_tokens = "text-embedding-3-large", 3072, None

        async def embed(self, text: str) -> list[float]:
            with request_work.provider_wait():
                await arrive("memories")
                return [1.0] + [0.0] * 3071

    async def handler(request: httpx.Request) -> httpx.Response:
        await arrive("documents")
        return _answer(json.loads(request.content)["input"])

    self_hosted.setattr(content_embedding, "get_embedder", lambda: Provider())
    async with _client(self_hosted, handler):
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            memories, documents = await content_embedding.query_vectors("who owns billing", MODEL)
    assert sorted(started) == ["documents", "memories"]
    assert (len(memories), len(documents)) == (3072, 1024)
    assert bag.provider_wait_ms == pytest.approx(250.0)


# -- logs --------------------------------------------------------------------------------------


SENTINEL = "zq-sentinel-7f3c-input-text"


async def test_no_log_record_of_the_compatible_client_carries_its_input(
    self_hosted: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A success, an answer of the wrong shape, an input refused as too long and an
    endpoint down: none of their log records, at any level, holds the text sent."""
    self_hosted.setattr(settings, "embedding_retry_total_s", 1.0)
    answers = iter(
        [
            lambda texts: _answer(texts),
            lambda texts: httpx.Response(200, json={"data": []}),
            lambda texts: httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        answer = next(answers, None)
        return answer(texts) if answer else httpx.Response(503, text=f"busy: {texts}")

    caplog.set_level(logging.DEBUG)
    async with _client(self_hosted, handler):
        embedder = content_embedding.content_embedder(MODEL)
        await embedder.embed_many([SENTINEL])
        with pytest.raises(MalformedEmbedding):
            await embedder.embed_many([SENTINEL])
        with pytest.raises(EmbedderInputTooLarge):
            await embedder.embed_many([SENTINEL])
        with pytest.raises(ProviderUnavailableError) as down:
            await embedder.embed(SENTINEL)
    assert SENTINEL not in str(down.value)
    assert caplog.records, "the client logged nothing to check"
    for record in caplog.records:
        logged = record.getMessage() + repr(record.args) + str(record.exc_text or "")
        assert SENTINEL not in logged, record.name

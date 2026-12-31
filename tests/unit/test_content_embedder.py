"""The content embedder under the Postgres authority
(docs/architecture/content-shards.md#the-content-embedder): the content endpoint settings
validate as the embedding ones do and, empty, leave content on the embedding provider's
prefix; the content root counts as a model endpoint only where content embeds there; a
self-hosted model named in `content_embedding_model` goes to `content_embedding_base_url`,
within its stated input limit, an answer naming another model is refused, and a namespace
still serving a prefix keeps the prefix, and one still serving the previous endpoint
model searches with it at its own endpoint; a memory-and-document query with one sends both
embeds at once and counts their waits as provider time once, loses only the documents
vector while the endpoint is down or its model is one this process cannot embed with, and
stops the endpoint's call when the memories embed fails; and the compatible client logs no
input."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from server.core import request_work
from server.core.errors import ModelCallRefused, ModelEndpointInsecure, ProviderUnavailableError
from server.embedding import compatible
from server.embedding import content as content_embedding
from server.embedding._provider import EmbedderInputTooLarge, MalformedEmbedding
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.prefix import PrefixEmbedder
from server.llm.embedding_route import Reads
from server.settings import Settings, settings
from tests.unit.clock_fake import ManualClock

# A search's reads: one standard namespace, which no route of these tests serves.
READS = Reads.of("acme", ("default",))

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


def _answer(texts: list[str], model: str = MODEL) -> httpx.Response:
    """The endpoint's answer, naming the model it serves, as text-embeddings-inference's
    does whatever model the request named."""
    data = [{"index": i, "embedding": [1.0] + [0.0] * 1023} for i in range(len(texts))]
    usage = {"total_tokens": len(texts)}
    return httpx.Response(200, json={"model": model, "data": data, "usage": usage})


def _client(monkeypatch: pytest.MonkeyPatch, handler: object) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    return client


# -- the settings ------------------------------------------------------------------------------


def test_the_content_provider_is_case_folded_and_names_only_an_endpoint() -> None:
    folded = Settings(_env_file=None, content_embedding_provider="Compatible")
    assert folded.content_embedding_provider == "compatible"
    for refused in ("openai", "local", "fake"):
        with pytest.raises(ValidationError, match="content_embedding_provider"):
            Settings(_env_file=None, content_embedding_provider=refused)


GATED = {
    "inference_gateway_required": True,
    "inference_gateway_hosts": "gw.example",
    "openai_base_url": "https://gw.example/v1",
    "anthropic_base_url": "https://gw.example",
}
POSTGRES = {"storage_authority": "postgres", "pg_dsn": "postgresql://loom@pg.example/loom"}


def test_a_required_gateway_refuses_a_content_endpoint_off_it() -> None:
    content = {"content_embedding_provider": "compatible", **POSTGRES}
    with pytest.raises(ValidationError, match="LOOM_CONTENT_EMBEDDING_BASE_URL at a host"):
        Settings(_env_file=None, content_embedding_base_url=ROOT, **content, **GATED)
    on = Settings(
        _env_file=None,
        content_embedding_base_url="https://gw.example/v1",
        **content,
        **GATED,
    )
    assert on.content_embedding_base_url == "https://gw.example/v1"


@pytest.mark.parametrize(("provider", "postgres"), [("", True), ("compatible", False), ("", False)])
def test_a_content_root_nothing_sends_to_is_no_model_endpoint(
    provider: str, postgres: bool
) -> None:
    """A content endpoint counts for the gateway, the endpoint posture and the residency
    places only with provider compatible under the Postgres authority: content embeds
    nowhere else."""
    content = {"content_embedding_provider": provider, **(POSTGRES if postgres else {})}
    plain = "http://loom-content-embedder:8080/v1"
    loose = Settings(_env_file=None, content_embedding_base_url=plain, **content)
    assert "content_embedding_base_url" not in dict(loose.model_endpoints())
    gated = Settings(_env_file=None, content_embedding_base_url=ROOT, **content, **GATED)
    assert gated.gateway_refusal() == ""
    sends = Settings(
        _env_file=None,
        content_embedding_base_url=plain,
        content_embedding_provider="compatible",
        **POSTGRES,
    )
    assert dict(sends.model_endpoints())["content_embedding_base_url"] == plain


def test_the_content_endpoint_parts_namespaces_only_where_content_embeds_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain-HTTP content endpoint makes jobs keep namespaces apart only while content can
    embed there: a ClickHouse-only process with the URL set keeps an org's rows together."""
    from server.llm import endpoint_posture

    monkeypatch.setattr(endpoint_posture, "observed", lambda: {})
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", "")
    monkeypatch.setattr(settings, "content_embedding_base_url", "http://embedder.internal:8080/v1")
    monkeypatch.setattr(settings, "content_embedding_provider", "compatible")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert endpoint_posture.keeps_namespaces_apart() is False
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert endpoint_posture.keeps_namespaces_apart() is True


def test_the_outbound_host_check_lists_the_content_endpoints() -> None:
    from server.settings import ENDPOINT_SETTINGS

    assert "content_embedding_base_url" in ENDPOINT_SETTINGS
    assert "content_embedding_previous_base_url" in ENDPOINT_SETTINGS


def test_the_previous_models_root_is_a_model_endpoint_only_under_the_postgres_authority() -> None:
    """The previous model's endpoint is sent queries under the Postgres authority whatever
    the content provider, as after a rollback to the prefix, and never under ClickHouse."""
    plain = "http://loom-content-embedder-previous:8080/v1"
    previous = {"content_embedding_previous_base_url": plain}
    loose = Settings(_env_file=None, **previous)
    assert "content_embedding_previous_base_url" not in dict(loose.model_endpoints())
    gated = Settings(_env_file=None, content_embedding_previous_base_url=ROOT, **GATED)
    assert gated.gateway_refusal() == ""
    sends = Settings(_env_file=None, **previous, **POSTGRES)
    assert dict(sends.model_endpoints())["content_embedding_previous_base_url"] == plain
    with pytest.raises(ValidationError, match="LOOM_CONTENT_EMBEDDING_PREVIOUS_BASE_URL at a host"):
        Settings(_env_file=None, content_embedding_previous_base_url=ROOT, **POSTGRES, **GATED)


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
    assert content_embedding.route_role(settings.content_model()) == "served"


@pytest.mark.parametrize(
    ("provider", "url", "model", "refusal"),
    [
        ("compatible", ROOT, "", "names the model the endpoint serves"),
        ("compatible", ROOT, "prefix:1024:text-embedding-3-large", "names the model"),
        ("compatible", "", MODEL, "needs LOOM_CONTENT_EMBEDDING_BASE_URL"),
        ("compatible", "content-embedder:8080/v1", MODEL, "HTTP\\(S\\) API root"),
        ("compatible", "https://u:p@embedder.example/v1", MODEL, "without credentials"),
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


def test_a_namespace_still_serving_a_prefix_embeds_with_it_beside_the_endpoint(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """A namespace that served the embedding provider's prefix before the endpoint was set
    searches with the prefix until its switch flips, while chunks embed with the endpoint;
    a namespace serving another endpoint model is one this process cannot embed, and its
    model is unavailable here."""
    served = FakeNGramEmbedder(dim=3072)
    self_hosted.setattr(settings, "embedding_model", served.model_name)
    self_hosted.setattr(content_embedding, "get_embedder", lambda: served)
    prefix = f"prefix:1024:{served.model_name}"
    assert settings.content_model_refusal(prefix) is None
    assert settings.content_model_refusal(MODEL) is None
    assert isinstance(content_embedding.content_embedder(prefix), PrefixEmbedder)
    endpoint = content_embedding.content_embedder(MODEL)
    assert isinstance(endpoint, compatible.CompatibleEmbedder)
    # The drain reads a model's route role without its embedder, so the two must agree.
    assert content_embedding.route_role(MODEL) == endpoint.route_role == "content"
    assert content_embedding.route_role(prefix) == served.route_role == "served"
    older = "open-weights/embed-older"
    assert "LOOM_CONTENT_EMBEDDING_PROVIDER=compatible" in str(
        settings.content_model_refusal(older)
    )
    with pytest.raises(ProviderUnavailableError, match="cannot embed"):
        content_embedding.content_embedder(older)


PREVIOUS = "open-weights/embed-older"
PREVIOUS_ROOT = "https://content-embedder-previous.example/v1"


@pytest.mark.parametrize(
    ("model", "url", "refusal"),
    [
        (PREVIOUS, "", "set together"),
        ("", PREVIOUS_ROOT, "set together"),
        (PREVIOUS, "content-embedder-previous:8080/v1", "HTTP\\(S\\) API root"),
        (PREVIOUS, "https://u:p@previous.example/v1", "without credentials"),
        (PREVIOUS, f"{PREVIOUS_ROOT}?key=x", "HTTP\\(S\\) API root"),
        ("prefix:1024:text-embedding-3-large", PREVIOUS_ROOT, "an endpoint model other than"),
        (MODEL, PREVIOUS_ROOT, "an endpoint model other than"),
    ],
)
def test_a_previous_model_that_names_no_other_endpoint_model_is_refused(
    self_hosted: pytest.MonkeyPatch, model: str, url: str, refusal: str
) -> None:
    self_hosted.setattr(settings, "content_embedding_previous_model", model)
    self_hosted.setattr(settings, "content_embedding_previous_base_url", url)
    with pytest.raises(ValueError, match=refusal):
        settings.content_previous_model()


def test_a_previous_model_resolves_no_content_model(self_hosted: pytest.MonkeyPatch) -> None:
    """The boot checks the previous model in a cell with no content namespace, where a
    content model the settings refuse does not stop it."""
    self_hosted.setattr(settings, "content_embedding_base_url", "")
    self_hosted.setattr(settings, "content_embedding_previous_model", PREVIOUS)
    self_hosted.setattr(settings, "content_embedding_previous_base_url", PREVIOUS_ROOT)
    assert settings.content_previous_model() == PREVIOUS
    with pytest.raises(ValueError, match="needs LOOM_CONTENT_EMBEDDING_BASE_URL"):
        settings.content_model()


def test_no_previous_model_is_none(self_hosted: pytest.MonkeyPatch) -> None:
    self_hosted.setattr(settings, "content_embedding_previous_model", "")
    self_hosted.setattr(settings, "content_embedding_previous_base_url", "")
    assert settings.content_previous_model() == ""


def test_the_content_input_limit_validates_as_the_embedding_one_does() -> None:
    for field in ("embedding_max_input_tokens", "content_embedding_max_input_tokens"):
        with pytest.raises(ValidationError, match="at least 64"):
            Settings(_env_file=None, **{field: 10})
        assert getattr(Settings(_env_file=None, **{field: 0}), field) == 0


async def test_the_content_endpoint_fits_its_inputs_within_its_stated_limit(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """With the model's context stated, a query is cut to it, a longer chunk is refused
    before it is sent, and windows are bounded by it; unstated, nothing is checked."""
    from server.knowledge.app import window_settings

    sent: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        sent.append(texts)
        return _answer(texts)

    long = "word " * 500
    async with _client(self_hosted, handler):
        assert content_embedding.content_embedder(MODEL).max_input_tokens is None
        self_hosted.setattr(settings, "content_embedding_max_input_tokens", 128)
        embedder = content_embedding.content_embedder(MODEL)
        assert isinstance(embedder, compatible.CompatibleEmbedder)
        assert embedder.max_input_tokens == int(128 * embedder.COUNT_SHARE)
        assert window_settings.bound(embedder) is not None
        await embedder.embed(long)
        with pytest.raises(EmbedderInputTooLarge):
            await embedder.embed_many([long])
    ((query,),) = sent
    assert embedder.count_tokens(query) <= embedder.max_input_tokens < embedder.count_tokens(long)


def test_a_content_endpoint_url_with_credentials_is_refused(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    self_hosted.setattr(settings, "content_embedding_base_url", "https://u:p@embedder.example/v1")
    with pytest.raises(
        ValueError, match=r"needs LOOM_CONTENT_EMBEDDING_BASE_URL, .* without credentials"
    ):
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


async def test_an_answer_naming_another_model_is_unavailable_and_cached_nowhere(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """A server rolled to other weights answers the old name with its own: the content
    endpoint's call fails as the endpoint down does and caches nothing, so the next call,
    answered by the model sent, reaches the endpoint again. The embedding endpoint's client
    does not check."""
    from server.embedding import _cache

    self_hosted.setattr(_cache, "cache_org", lambda: "acme")
    self_hosted.setattr(settings, "embedding_cache_shared", False)
    _cache._cache.clear()
    served = [f"{MODEL}-rev2", MODEL]
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        sent.extend(texts)
        return _answer(texts, model=served[0])

    async with _client(self_hosted, handler):
        embedder = content_embedding.content_embedder(MODEL)
        with pytest.raises(ProviderUnavailableError, match="answered by another model") as wrong:
            await embedder.embed("who owns billing")
        assert f"{MODEL}-rev2" not in str(wrong.value)
        with pytest.raises(ProviderUnavailableError):
            await embedder.embed_many(["a chunk"])
        served.pop(0)
        assert len(await embedder.embed("who owns billing")) == 1024
        assert _cache.last_tier() == "miss"
        await embedder.embed("who owns billing")
        assert _cache.last_tier() == "process"
        memories = compatible.CompatibleEmbedder(model="other", dim=1024, base_url=ROOT, api_key="")
        assert len(await memories.embed("unchecked")) == 1024
    _cache._cache.clear()
    assert sent == ["who owns billing", "a chunk", "who owns billing", "unchecked"]


async def test_a_query_of_a_model_this_process_cannot_embed_loses_only_its_documents_vector(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """A namespace still serving an endpoint model the process no longer embeds with: its
    query keeps the memories vector, has no documents vector and sends nothing to the
    endpoint."""
    served = FakeNGramEmbedder(dim=3072)
    self_hosted.setattr(content_embedding, "get_embedder", lambda: served)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a model this process cannot embed reached the endpoint")

    async with _client(self_hosted, handler):
        memories, documents = await content_embedding.query_vectors(
            "who owns billing", "open-weights/embed-older", reads=READS
        )
    assert memories == await served.embed("who owns billing")
    assert documents is None


@pytest.mark.parametrize("provider", ["compatible", ""])
async def test_a_query_of_the_previous_model_embeds_at_its_endpoint_and_a_chunk_nowhere(
    self_hosted: pytest.MonkeyPatch, provider: str
) -> None:
    """After a change of the endpoint's model, or a rollback to the prefix, a namespace still
    serving the old model searches with it at the previous endpoint, with the content key
    and the model checked; a chunk queued under it is not embedded, so the old endpoint
    takes no backfill."""
    served = FakeNGramEmbedder(dim=3072)
    self_hosted.setattr(content_embedding, "get_embedder", lambda: served)
    self_hosted.setattr(settings, "embedding_model", served.model_name)
    self_hosted.setattr(settings, "content_embedding_provider", provider)
    if not provider:
        self_hosted.setattr(settings, "content_embedding_base_url", "")
        self_hosted.setattr(settings, "content_embedding_model", "")
    self_hosted.setattr(settings, "content_embedding_previous_model", PREVIOUS)
    self_hosted.setattr(settings, "content_embedding_previous_base_url", PREVIOUS_ROOT)
    answered = [PREVIOUS, MODEL]
    sent: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((str(request.url), request.headers["authorization"], body["model"]))
        return _answer(body["input"], model=answered[0])

    async with _client(self_hosted, handler):
        memories, documents = await content_embedding.query_vectors(
            "who owns billing", PREVIOUS, reads=READS
        )
        with pytest.raises(ProviderUnavailableError, match="cannot embed"):
            content_embedding.content_embedder(PREVIOUS)
        answered.pop(0)
        _, wrong = await content_embedding.query_vectors("who else", PREVIOUS, reads=READS)
    assert memories == await served.embed("who owns billing")
    assert documents is not None and len(documents) == 1024
    assert wrong is None
    want = (f"{PREVIOUS_ROOT}/embeddings", "Bearer content-test-key", PREVIOUS)
    assert sent == [want, want]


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
            memories, documents = await content_embedding.query_vectors(
                "who owns billing", MODEL, reads=READS
            )
    assert sorted(started) == ["documents", "memories"]
    assert documents is not None and (len(memories), len(documents)) == (3072, 1024)
    assert bag.provider_wait_ms == pytest.approx(250.0)


async def test_the_endpoint_down_loses_only_the_documents_vector(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """The memories vector still comes back, and the documents vector is None, which the
    search names in its coverage while it answers documents lexically."""
    self_hosted.setattr(settings, "embedding_retry_total_s", 1.0)
    served = FakeNGramEmbedder(dim=3072)
    self_hosted.setattr(content_embedding, "get_embedder", lambda: served)
    async with _client(self_hosted, lambda request: httpx.Response(503)):
        memories, documents = await content_embedding.query_vectors(
            "who owns billing", MODEL, reads=READS
        )
    assert memories == await served.embed("who owns billing")
    assert documents is None


async def test_a_query_the_endpoint_refuses_with_a_4xx_loses_only_its_documents_vector(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """A non-truncating endpoint answers a long query 413, which is not retried: the
    content search answers lexically, as for an endpoint that is down."""
    async with _client(self_hosted, lambda request: httpx.Response(413)):
        assert (
            await content_embedding.documents_vector("who owns billing", MODEL, reads=READS) is None
        )


async def test_a_refused_or_insecure_endpoint_loses_only_the_documents_vector() -> None:
    """A restricted scope's endpoint not listed as allowed refuses before a byte leaves:
    the documents' vector leg is lost, not the search. Any other error still fails."""

    class Refusing:
        def __init__(self, error: BaseException) -> None:
            self.error = error

        async def embed(self, text: str) -> list[float]:
            raise self.error

    for error in (ModelEndpointInsecure("plain http"), ModelCallRefused("refused")):
        embedder: Any = Refusing(error)
        assert await content_embedding._documents_vector(embedder, "q") is None
    broken: Any = Refusing(RuntimeError("a bug"))
    with pytest.raises(RuntimeError):
        await content_embedding._documents_vector(broken, "q")
    server_error: Any = Refusing(
        httpx.HTTPStatusError(
            "boom", request=httpx.Request("POST", "http://x"), response=httpx.Response(500)
        )
    )
    with pytest.raises(httpx.HTTPStatusError):
        await content_embedding._documents_vector(server_error, "q")


async def test_a_failed_memories_embed_stops_the_endpoints_call(
    self_hosted: pytest.MonkeyPatch,
) -> None:
    """The query fails with the memories embed, and the endpoint's call in flight is
    cancelled before it answers, so it sends no retry for a request that has ended."""
    arrived = asyncio.Event()
    cancelled: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        arrived.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("documents")
            raise
        raise AssertionError("the endpoint's call was not cancelled")

    class Down:
        model_name, dim, max_input_tokens = "text-embedding-3-large", 3072, None

        async def embed(self, text: str) -> list[float]:
            await asyncio.wait_for(arrived.wait(), timeout=5)
            raise ProviderUnavailableError("the embedding provider did not answer")

    self_hosted.setattr(content_embedding, "get_embedder", lambda: Down())
    async with _client(self_hosted, handler):
        with pytest.raises(ProviderUnavailableError, match="embedding provider"):
            await content_embedding.query_vectors("who owns billing", MODEL, reads=READS)
    assert cancelled == ["documents"]


# -- logs --------------------------------------------------------------------------------------


SENTINEL = "zq-sentinel-7f3c-input-text"


async def test_no_log_record_of_the_compatible_client_carries_its_input(
    self_hosted: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A success, an answer of the wrong shape, an input refused as too long and an
    endpoint down: none of their log records, at any level, holds the text sent."""
    self_hosted.setattr(settings, "embedding_retry_total_s", 1.0)
    answers: Iterator[Callable[[list[str]], httpx.Response]] = iter(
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

"""The send point an org's route stands in at (`server.embedding.routed`), through the fake
embedder: a routed call's vectors come from the route in batches the reply bound sets,
cached under the route's own model and metered at no cost, each call under its caller's
timeout; a route's failure falls back or holds as its fallback says, and a search's query
never reaches the route."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from server.clients import embedding_route as transport
from server.core.errors import EmbeddingRouteHeld
from server.core.hosts import Admission
from server.embedding import routed
from server.embedding.fake import FakeNGramEmbedder
from server.llm import customer, embedding_route
from server.llm.embedding_route import Route
from server.observability import cost_accumulator, genai
from tests.unit.switch_state import routes_read_now

SPACE = "space-a"
ROUTED = [9.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]


def _route(**kw: Any) -> Route:
    values: dict[str, Any] = {
        "org": "acme",
        "base_url": "https://embed.acme.example/v1",
        "key": "k",
        "key_lost": False,
        "fallback": False,
        "concurrency": 4,
        "spaces": frozenset({SPACE}),
        "generation": 1,
        "held": False,
        "admitted_host": "",
        "admitted_private": False,
        "admitted_ranges": (),
    }
    return Route(**{**values, **kw})


class _Endpoint:
    def __init__(self) -> None:
        self.calls: list[tuple[transport.Call, list[str]]] = []
        self.fail: transport.RouteFailure | None = None
        self.fail_after = 0  # requests answered before `fail` is raised

    async def post(self, call: transport.Call, texts: list[str]) -> tuple[list[list[float]], int]:
        if self.fail is not None and len(self.calls) >= self.fail_after:
            raise self.fail
        self.calls.append((call, texts))
        return [list(ROUTED) for _ in texts], 3 * len(texts)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Endpoint]:
    fake = _Endpoint()
    monkeypatch.setattr(routed.transport, "post", fake.post)

    async def standard(org: str, namespace: str, host: str = "") -> bool:
        return namespace == "docs"

    monkeypatch.setattr(embedding_route, "in_scope", standard)
    embedding_route._breakers.clear()
    genai.set_identity(org="acme", namespace="docs", operation="memory.set")
    yield fake
    genai._identity.set(None)
    embedding_route._breakers.clear()


def _embedder(dim: int = 8) -> FakeNGramEmbedder:
    return FakeNGramEmbedder(dim=dim, space=SPACE)


def _many(embedder: FakeNGramEmbedder, texts: list[str]) -> list[list[float]]:
    async def run() -> list[list[float]]:
        with embedding_route.storing("acme", "docs"):
            return await embedder.embed_many(texts)

    return asyncio.run(run())


def test_a_routed_document_call_takes_the_routes_vectors_once_and_caches_them(endpoint):
    routes_read_now({"acme": _route()})
    embedder = _embedder()
    assert _many(embedder, ["one", "two"]) == [ROUTED, ROUTED]
    [(call, texts)] = endpoint.calls
    assert texts == ["one", "two"]
    assert (call.model, call.dimensions, call.dim) == (embedder.model_name, None, 8)
    assert (call.org, call.concurrency, call.key) == ("acme", _route().concurrency, "k")
    assert _many(embedder, ["one", "two"]) == [ROUTED, ROUTED]
    assert len(endpoint.calls) == 1  # the route's own cache model held them


def test_the_calls_admission_allows_loopback_only_under_the_development_setting(
    endpoint, settings_override
) -> None:
    admitted = ("gpu.acme.internal", True, ("127.0.0.1/32",))
    routes_read_now(
        {
            "acme": _route(
                admitted_host=admitted[0],
                admitted_private=admitted[1],
                admitted_ranges=admitted[2],
            )
        }
    )
    _many(_embedder(), ["one"])
    settings_override(embedding_route_allow_loopback_http=True)
    _many(_embedder(), ["two"])
    assert [call.admitted for call, _ in endpoint.calls] == [
        Admission(*admitted),
        Admission(*admitted, loopback=True),
    ]


@pytest.mark.parametrize(
    ("caller", "timeout", "pooled"),
    [("request", 3.5, True), ("job", 42.0, True), ("verification", 42.0, False)],
)
def test_a_call_waits_the_timeout_of_its_caller(
    endpoint, settings_override, caller: str, timeout: float, pooled: bool
) -> None:
    """A request's call takes `embedding_route_request_timeout_s`. A call made for an org
    outside a request (`customer.for_org`) and a verification's canary take
    `embedding_route_job_timeout_s`, the canary on a client of its own."""
    settings_override(embedding_route_request_timeout_s=3.5, embedding_route_job_timeout_s=42.0)
    routes_read_now({"acme": _route()})

    async def run() -> None:
        with contextlib.ExitStack() as scopes:
            if caller == "verification":
                scopes.enter_context(embedding_route.verifying(_route(spaces=frozenset())))
            else:
                if caller == "job":
                    scopes.enter_context(customer.for_org("acme", namespace="docs"))
                scopes.enter_context(embedding_route.storing("acme", "docs"))
            await _embedder().embed_many(["one"])

    asyncio.run(run())
    [(call, _)] = endpoint.calls
    assert (call.timeout_s, call.pooled) == (timeout, pooled)


def test_a_new_generation_reads_none_of_the_last_ones_cached_vectors(endpoint) -> None:
    routes_read_now({"acme": _route()})
    _many(_embedder(), ["one"])
    routes_read_now({"acme": _route(generation=2)})
    _many(_embedder(), ["one"])
    assert len(endpoint.calls) == 2


def test_a_search_query_never_reaches_the_route(endpoint) -> None:
    routes_read_now({"acme": _route()})
    embedder = _embedder()
    assert asyncio.run(embedder.embed("what is it")) != ROUTED
    assert endpoint.calls == []


def test_a_routed_calls_tokens_are_metered_at_no_cost(endpoint) -> None:
    routes_read_now({"acme": _route()})

    async def run() -> Any:
        acc = cost_accumulator.begin_op()
        with embedding_route.storing("acme", "docs"):
            await _embedder().embed_many(["one", "two"])
        return acc

    acc = asyncio.run(run())
    assert acc.embed_tokens == 6
    assert acc.cost_usd == 0
    assert acc.unpriced_calls == 0


def test_a_batch_goes_out_in_requests_the_reply_bound_sets(endpoint) -> None:
    routes_read_now({"acme": _route()})
    texts = [f"text {i}" for i in range(2000)]
    _many(_embedder(dim=3072), texts)
    sizes = [len(t) for _, t in endpoint.calls]
    assert len(sizes) == 63 and max(sizes) == 32
    assert [t for _, batch in endpoint.calls for t in batch] == texts
    endpoint.calls.clear()
    routed_texts = [f"other {i}" for i in range(2000)]
    _many(_embedder(dim=1024), routed_texts)
    assert len(endpoint.calls) == 21


def test_a_request_keeps_the_deployments_token_bound() -> None:
    embedder = _embedder(dim=3072)
    text = "word " * 100
    n = embedder.count_tokens(text)
    batches = routed._batches(embedder, [text] * 10, 32, None, 2 * n + n // 2)
    assert [len(b) for b in batches] == [2, 2, 2, 2, 2]


def test_a_request_keeps_the_deployments_input_bound(endpoint) -> None:
    routes_read_now({"acme": _route()})
    embedder = _embedder(dim=1024)  # the reply bound alone allows 96 inputs

    async def run() -> None:
        with embedding_route.storing("acme", "docs"):
            await routed.send(embedder, ["t"] * 100, embedder._vectors, request_inputs=32)

    asyncio.run(run())
    assert [len(texts) for _, texts in endpoint.calls] == [32, 32, 32, 4]


def test_a_failing_route_holds_the_text_with_its_fallback_off(endpoint) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    endpoint.fail = transport.RouteFailure("answered HTTP 500")
    with pytest.raises(EmbeddingRouteHeld) as held:
        _many(_embedder(), ["one"])
    assert "answered HTTP 500" in held.value.message
    assert embedding_route._breaker(_route()).failures == 1


def test_a_busy_route_holds_for_the_wait_it_asked_and_opens_no_breaker(endpoint) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    endpoint.fail = transport.RouteFailure("asked to wait", busy=True, retry_after_s=12)
    with pytest.raises(EmbeddingRouteHeld) as held:
        _many(_embedder(), ["one"])
    assert held.value.extra["retry_after_s"] == 12
    assert embedding_route._breaker(_route()).failures == 0


def test_a_failing_route_sends_the_texts_left_to_the_deployment_with_its_fallback_on(
    endpoint, settings_override
) -> None:
    settings_override(embedding_route_breaker_failures=1)
    routes_read_now({"acme": _route(fallback=True)})
    embedder = _embedder(dim=3072)
    endpoint.fail = transport.RouteFailure("no answer within 30 s")
    endpoint.fail_after = 1
    texts = [f"text {i}" for i in range(40)]
    got = _many(embedder, texts)
    assert got[:32] == [ROUTED] * 32
    assert got[32:] == [embedder._embed_raw(t) for t in texts[32:]]
    assert embedding_route.open_for(_route(fallback=True)) > 0
    # The breaker is open: the next call goes to the deployment without asking the route.
    endpoint.fail = None
    calls = len(endpoint.calls)
    _many(embedder, ["fresh"])
    assert len(endpoint.calls) == calls


def test_a_verifications_call_is_uncached_and_its_failure_is_raised(endpoint) -> None:
    route = _route(spaces=frozenset())

    async def verify(texts: list[str]) -> list[list[float]]:
        with embedding_route.verifying(route):
            return await _embedder().embed_many(texts)

    asyncio.run(verify(["one"]))
    asyncio.run(verify(["one"]))
    assert len(endpoint.calls) == 2
    endpoint.fail = transport.RouteFailure("answered HTTP 401")
    with pytest.raises(transport.RouteFailure):
        asyncio.run(verify(["one"]))
    assert embedding_route._breaker(route).failures == 0


def test_unit_scales_each_vector_and_leaves_a_zero_one() -> None:
    assert routed.unit([[3.0, 4.0], [0.0, 0.0]]) == [[0.6, 0.8], [0.0, 0.0]]


def _query(embedder: FakeNGramEmbedder, text: str, *namespaces: str) -> list[float]:
    async def run() -> list[float]:
        with embedding_route.reading(embedding_route.Reads.of("acme", namespaces)):
            return await embedder.embed(text)

    return asyncio.run(run())


def test_a_query_reading_the_routes_scope_alone_takes_the_routes_vector(
    endpoint, settings_override
) -> None:
    """Fails when a search's query whose reads the route carries goes to the deployment, so
    its vector is compared with stored vectors of another model, or when its request may
    outlast half the search's embed bound."""
    settings_override(memory_search_embed_bound_s=4.0, embedding_route_request_timeout_s=30.0)
    routes_read_now({"acme": _route()})
    embedder = _embedder()
    assert _query(embedder, "what is it", "docs") == ROUTED
    [(call, _)] = endpoint.calls
    assert call.timeout_s == 2.0
    assert _query(embedder, "and this", "docs", "secret-ns") != ROUTED
    assert len(endpoint.calls) == 1


@pytest.mark.parametrize("busy", [False, True])
def test_a_query_the_route_fails_goes_to_the_deployment_whatever_the_fallback(
    endpoint, busy: bool
) -> None:
    """Fails when a search waits on a held route instead of answering from the deployment's
    embedder."""
    routes_read_now({"acme": _route(fallback=False)})
    endpoint.fail = transport.RouteFailure("answered HTTP 503", busy=busy, retry_after_s=5)
    embedder = _embedder()
    assert _query(embedder, "what is it", "docs") == embedder._embed_raw("what is it")
    assert embedding_route._breaker(_route()).failures == (0 if busy else 1)


def test_a_query_the_route_answers_too_late_holds_none_of_the_orgs_writes(
    endpoint, settings_override
) -> None:
    """Fails when a search's query that runs out of its short wait counts toward the
    route's breaker or stands as its last error: slow queries during heavy ingestion would
    open it, and hold every stored text of an org whose fallback is off."""
    settings_override(embedding_route_breaker_failures=3)
    routes_read_now({"acme": _route(fallback=False)})
    endpoint.fail = transport.RouteFailure("no answer within 1.25 s", timed_out=True)
    embedder = _embedder()
    for query in ("one", "two", "three"):
        assert _query(embedder, query, "docs") == embedder._embed_raw(query)
    held = embedding_route._breaker(_route())
    assert (held.failures, held.open_until, held.kept) == (0, 0.0, False)
    endpoint.fail = None
    assert _many(embedder, ["stored text"]) == [ROUTED]


def test_queries_a_route_keeps_answering_too_late_skip_it_in_this_process_alone(
    endpoint, monkeypatch, settings_override
) -> None:
    """Fails when a route that answers stored text but no search's query in its short wait
    adds that wait to each search of its org until a recheck fails it, or to several
    searches each time the skip runs out, when the searches' skip reaches the route's
    breaker or its calls of stored text, or when a query answered in time leaves the late
    count, so a route that recovered is skipped after its next late query."""
    settings_override(embedding_route_breaker_failures=3, embedding_route_breaker_open_s=30)
    routes_read_now({"acme": _route(fallback=False)})
    tried: list[str] = []

    async def late_for_queries(call: transport.Call, texts: list[str]) -> Any:
        tried.append(texts[0])
        if texts[0].startswith(("stored", "in time")):
            return [list(ROUTED) for _ in texts], 3
        raise transport.RouteFailure("no answer within 1.25 s", timed_out=True)

    monkeypatch.setattr(routed.transport, "post", late_for_queries)
    embedder = _embedder()
    assert _query(embedder, "one", "docs") == embedder._embed_raw("one")
    assert _many(embedder, ["stored text"]) == [ROUTED]  # leaves the queries' count
    for query in ("two", "three", "four"):
        assert _query(embedder, query, "docs") == embedder._embed_raw(query)
    assert tried == ["one", "stored text", "two", "three"]  # "four" skipped the route
    held = embedding_route._breaker(_route())
    assert (held.failures, held.open_until, held.kept) == (0, 0.0, False)
    assert _many(embedder, ["stored again"]) == [ROUTED]
    held.queries_skip_until = 0.0  # the skip has run out
    # One late query starts the skip again: only an answered query resets the count.
    for query in ("five", "six"):
        assert _query(embedder, query, "docs") == embedder._embed_raw(query)
    assert tried[-2:] == ["stored again", "five"]
    held.queries_skip_until = 0.0
    assert _query(embedder, "in time", "docs") == ROUTED
    # After an answered query, one late query goes to the route and starts no skip.
    assert _query(embedder, "seven", "docs") == embedder._embed_raw("seven")
    assert tried[-2:] == ["in time", "seven"]
    assert held.queries_skip_until == 0.0


def test_a_route_failure_in_a_jobs_lane_is_the_providers_and_a_busy_one_a_hold(
    endpoint,
) -> None:
    """Fails when a route that did not answer is held inside a job's lane, where only a
    provider failure makes the lane probe it, or when a route asking to wait is probed."""
    from server.core.errors import ProviderUnavailableError

    routes_read_now({"acme": _route(fallback=False)})

    def isolated() -> list[list[float]]:
        async def run() -> list[list[float]]:
            with embedding_route.isolating(), embedding_route.storing("acme", "docs"):
                return await _embedder().embed_many(["one"])

        return asyncio.run(run())

    endpoint.fail = transport.RouteFailure("answered HTTP 500")
    with pytest.raises(ProviderUnavailableError) as down:
        isolated()
    assert down.value.extra["provider"] == "embed-route" and "HTTP 500" in down.value.message
    endpoint.fail = transport.RouteFailure("asked to wait", busy=True, retry_after_s=7)
    with pytest.raises(EmbeddingRouteHeld):
        isolated()


def test_a_request_carries_the_routes_own_concurrency(endpoint) -> None:
    """Fails when a process sends a route fewer or more calls at once than the route's
    concurrency, however many processes are live."""
    routes_read_now({"acme": _route(concurrency=5)})
    _many(_embedder(), ["one"])
    [(call, _)] = endpoint.calls
    assert call.concurrency == 5

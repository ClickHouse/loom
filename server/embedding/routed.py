"""The send point an org's embedding route stands in at (`server.llm.embedding_route`).

Each embedder that can be routed (openai, compatible, local, fake) prepares its texts as
it always does (cut and counted by its own limits, a query whitespace-normalised and given
its model's query prefix) and sends them from one place, `send`, which posts them to the
org's endpoint when the call's choice names a route, and to the deployment's provider
otherwise. The choice is made once per call, at the top of `embed` and `embed_many` and
before any cache (`call`), since the caches key by the model they are given: a routed call
caches under its route's own model (`Route.cache_model`). A send point reached with no
choice in hand (a rebuild's fetch, a connection check) makes it there.

A routed call goes out in requests of at most `route_inputs(dim)` inputs (and at most the
deployment embedder's own per-request token bound), with the model name and the
`dimensions` the deployment embedder sends. When the route does not answer, refuses, or
answers with anything but the vectors asked for, the texts not yet embedded go to the
deployment's provider in the same call with the route's fallback on, and the call raises
`EmbeddingRouteHeld` with it off: the route's failure, never the text's.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import ClassVar, Protocol

from server.clients import embedding_route as transport
from server.llm import customer, embedding_route
from server.llm.embedding_route import Route
from server.settings import settings

Send = Callable[[list[str]], Awaitable[list[list[float]]]]


class Routable(Protocol):
    """What the route needs of the embedder it stands in for."""

    dim: int
    model_name: str
    # The `embedding_space` fingerprint of the configuration it was built from; '' for an
    # embedder no route serves.
    space: str
    # Whether a route's answers are scaled to unit length, as the embedder's own are.
    route_unit: ClassVar[bool]

    def count_tokens(self, text: str) -> int: ...

    def route_model(self) -> str:
        """The model name the deployment embedder sends."""
        ...

    def route_dimensions(self) -> int | None:
        """The `dimensions` the deployment embedder sends; None when it sends none."""
        ...


# The choice `call` made for the embedder whose `embed` or `embed_many` runs: (its space,
# the route, or None for the deployment's embedder).
_chosen: ContextVar[tuple[str, Route | None] | None] = ContextVar("loom_route_chosen", default=None)


@contextlib.asynccontextmanager
async def call(embedder: Routable, *, query: bool) -> AsyncIterator[str | None]:
    """Make the route choice for one `embed` (`query`) or `embed_many` of `embedder`, held
    for its send point; yields the model its caches key by: the route's, '' for a
    verification's call (no cache), None for the deployment embedder's own."""
    route = await embedding_route.choose(embedder.space, query=query)
    token = _chosen.set((embedder.space, route))
    try:
        if route is None:
            yield None
        elif embedding_route.is_verifying():
            yield ""
        else:
            yield route.cache_model(embedder.space)
    finally:
        _chosen.reset(token)


async def unroutable(*, query: bool) -> None:
    """The route check of an embedder no route stands in for (gemini, bedrock): raises
    EmbeddingRouteHeld for a call carrying an org's routed stored text whose fallback is
    off, since no route can serve it."""
    await embedding_route.choose("", query=query)


async def _route_for(embedder: Routable) -> Route | None:
    chosen = _chosen.get()
    if chosen is not None and chosen[0] == embedder.space:
        return chosen[1]
    return await embedding_route.choose(embedder.space, query=False)


async def send(
    embedder: Routable,
    texts: list[str],
    deployment: Send,
    *,
    limit: int | None = None,
    request_tokens: int | None = None,
) -> list[list[float]]:
    """The vectors of the prepared `texts`: from the call's route, else from `deployment`,
    the embedder's own send. `limit`: each text's token limit, checked before the route's
    first request when `deployment` checks it itself; `request_tokens`: the deployment
    embedder's bound on one request's tokens, kept by the route's requests too."""
    route = await _route_for(embedder)
    if route is None or not texts:
        return await deployment(texts)
    batches = _batches(embedder, texts, limit, request_tokens)
    got: list[list[float]] = []
    try:
        for batch in batches:
            got += await _post(embedder, route, batch)
    except transport.RouteFailure as failure:
        if embedding_route.is_verifying():
            raise
        if not failure.busy:
            embedding_route.failed(route, failure.why)
        if route.fallback:
            if embedder.route_unit:
                got = unit(got)
            return got + await deployment(texts[len(got) :])
        if failure.busy:
            raise embedding_route.held(route, failure.why, wait_s=failure.retry_after_s) from None
        raise embedding_route.held(route, failure.why) from None
    if not embedding_route.is_verifying():
        embedding_route.answered(route)
    return unit(got) if embedder.route_unit else got


async def cached_many(
    embedder: Routable, model: str, texts: list[str], deployment: Send, **send_args: int | None
) -> list[list[float]]:
    """`send` for the texts the process cache does not hold under `model`, a route's, each
    kept there after: a document batch of an embedder that caches none of its own."""
    from server.embedding._provider import filled, split_cached, store

    results, misses, _ = split_cached(model, texts)
    if misses:
        got = await send(embedder, [t for _, t in misses], deployment, **send_args)
        for (index, text), vec in zip(misses, got, strict=True):
            store(model, results, index, text, vec)
    return filled(results)


def _batches(
    embedder: Routable, texts: list[str], limit: int | None, request_tokens: int | None
) -> list[list[str]]:
    """`texts` cut into the route's requests, each text past `limit` refused first."""
    from server.embedding._provider import check_size

    most = transport.route_inputs(embedder.dim)
    batches: list[list[str]] = []
    batch: list[str] = []
    tokens = 0
    for text in texts:
        if limit is not None:
            n = check_size(text, limit, embedder.model_name, count=embedder.count_tokens)
        else:
            n = embedder.count_tokens(text) if request_tokens else 0
        if batch and (len(batch) == most or (request_tokens and tokens + n > request_tokens)):
            batches.append(batch)
            batch, tokens = [], 0
        batch.append(text)
        tokens += n
    if batch:
        batches.append(batch)
    return batches


async def _post(embedder: Routable, route: Route, texts: list[str]) -> list[list[float]]:
    timeout = (
        settings.embedding_route_job_timeout_s
        if customer.job_call() or embedding_route.is_verifying()
        else settings.embedding_route_request_timeout_s
    )
    vectors, tokens = await transport.post(
        transport.Call(
            org=route.org,
            generation=route.generation,
            base_url=route.base_url,
            key=route.key,
            concurrency=route.concurrency,
            admitted=transport.Admission(
                route.admitted_host, route.admitted_private, route.admitted_ranges
            ),
            model=embedder.route_model(),
            dimensions=embedder.route_dimensions(),
            dim=embedder.dim,
            timeout_s=timeout,
        ),
        texts,
    )
    from server.embedding._provider import count_tokens
    from server.observability.cost_accumulator import report_embed

    # The org's own compute: its tokens are counted, at no cost to the deployment.
    counted = tokens or sum(map(count_tokens, texts))
    report_embed(embedder.model_name, counted, estimated=not tokens, org_compute=True)
    return vectors


def unit(vectors: list[list[float]]) -> list[list[float]]:
    """Each vector scaled to unit length, as the local embedder's own are."""
    out = []
    for vec in vectors:
        norm = math.sqrt(sum(x * x for x in vec))
        out.append([x / norm for x in vec] if norm else vec)
    return out

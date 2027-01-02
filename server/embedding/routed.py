"""The send point an org's embedding route stands in at (`server.llm.embedding_route`,
docs/architecture/embedding-routes.md).

Each routable embedder prepares its texts as it always does and sends them from one place,
`send`. `call` makes the route choice once per `embed` or `embed_many`, before any cache,
since a routed call caches under its route's own model (`Route.cache_model`); a send point
reached with no choice in hand (a rebuild's fetch, a connection check) makes it there.

A process sends a route at most the route's concurrency at once. When the route fails, the
texts not yet embedded go to the deployment's provider with the route's fallback on and for
a search's query, which waits for the route at most half of `memory_search_embed_bound_s`;
otherwise the call raises `EmbeddingRouteHeld`, or inside a job's route lane
(`embedding_route.isolating`) `ProviderUnavailableError`, which the lane's probe tells from
a route that is down. A search's query the route does not answer in that time counts
against the route nowhere: the route may answer the longer calls of stored text in time.
After a few such queries in a row, this process's searches alone skip the route for a
while (`embedding_route.query_late`).
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import ClassVar, Protocol

from server.clients import embedding_route as transport
from server.core.errors import ProviderUnavailableError
from server.core.hosts import Admission
from server.core.token_counter import estimated_tokens
from server.llm import customer, embedding_route
from server.llm.embedding_route import Choice
from server.settings import settings

Send = Callable[[list[str]], Awaitable[list[list[float]]]]


class Routable(Protocol):
    """What the route needs of the embedder it stands in for."""

    dim: int
    model_name: str
    # The `embedding_space` fingerprint of the configuration it was built from; '' for an
    # embedder no route serves.
    space: str
    # The role of the route that stands in for it (`embedding_route.ROLES`).
    route_role: str
    # Whether a route's answers are scaled to unit length, as the embedder's own are.
    route_unit: ClassVar[bool]

    def count_tokens(self, text: str) -> int: ...

    def route_model(self) -> str:
        """The model name the deployment embedder sends."""
        ...

    def route_dimensions(self) -> int | None:
        """The `dimensions` the deployment embedder sends; None when it sends none."""
        ...


# The choice `call` made for the embedder whose `embed` or `embed_many` runs: (its space
# and role, the choice, or None for the deployment's embedder).
_chosen: ContextVar[tuple[str, str, Choice | None] | None] = ContextVar(
    "loom_route_chosen", default=None
)


@contextlib.asynccontextmanager
async def call(embedder: Routable, *, query: bool) -> AsyncIterator[str | None]:
    """Make the route choice for one `embed` (`query`) or `embed_many` of `embedder`, held
    for its send point; yields the model its caches key by: the route's, '' for a
    verification's call (no cache), None for the deployment embedder's own."""
    choice = await embedding_route.choose(embedder.space, query=query, role=embedder.route_role)
    token = _chosen.set((embedder.space, embedder.route_role, choice))
    try:
        if choice is None:
            yield None
        elif embedding_route.is_verifying():
            yield ""
        else:
            yield choice.route.cache_model(embedder.space)
    finally:
        _chosen.reset(token)


async def unroutable(*, query: bool) -> None:
    """The route check of an embedder no route stands in for (gemini, bedrock): raises
    EmbeddingRouteHeld for a call carrying an org's routed stored text whose fallback is
    off, since no route can serve it."""
    await embedding_route.choose("", query=query)


async def _choice_for(embedder: Routable) -> Choice | None:
    chosen = _chosen.get()
    if chosen is not None and chosen[:2] == (embedder.space, embedder.route_role):
        return chosen[2]
    return await embedding_route.choose(embedder.space, query=False, role=embedder.route_role)


async def send(
    embedder: Routable,
    texts: list[str],
    deployment: Send,
    *,
    limit: int | None = None,
    request_tokens: int | None = None,
    request_inputs: int | None = None,
) -> list[list[float]]:
    """The vectors of the prepared `texts`: from the call's route, else from `deployment`,
    the embedder's own send. `limit`: each text's token limit, checked before the route's
    first request when `deployment` checks it itself; `request_tokens` and
    `request_inputs`: the deployment embedder's bounds on one request's tokens and inputs,
    kept by the route's requests too. When the route fails, the texts not yet embedded go
    to `deployment` with its fallback on or for a search's query, and the call raises
    EmbeddingRouteHeld otherwise: the route's failure, never the text's."""
    choice = await _choice_for(embedder)
    if choice is None or not texts:
        return await deployment(texts)
    route = choice.route
    most = transport.route_inputs(embedder.dim)
    if request_inputs:
        most = min(most, request_inputs)
    # Exact counts of a batch would hold the event loop.
    batches = await asyncio.to_thread(_batches, embedder, texts, most, limit, request_tokens)
    got: list[list[float]] = []
    try:
        for batch in batches:
            got += await _post(embedder, choice, batch)
    except transport.RouteFailure as failure:
        if embedding_route.is_verifying():
            raise
        if choice.searching and failure.timed_out:
            # A search's short wait running out says nothing of the route's other calls.
            embedding_route.query_late(route)
        elif not failure.busy:
            embedding_route.failed(route, failure.why)
        if route.fallback or choice.searching:
            if embedder.route_unit:
                got = unit(got)
            return got + await deployment(texts[len(got) :])
        if failure.busy or not embedding_route.is_isolating():
            raise embedding_route.held(route, failure.why, wait_s=failure.retry_after_s) from None
        raise ProviderUnavailableError(
            f"the org's embedding route {failure.why}",
            provider=embedding_route.PROVIDER,
            model=embedder.model_name,
        ) from None
    if not embedding_route.is_verifying():
        embedding_route.answered(route, query=choice.searching)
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
    embedder: Routable,
    texts: list[str],
    most: int,
    limit: int | None,
    request_tokens: int | None,
) -> list[list[str]]:
    """`texts` cut into the route's requests of at most `most` inputs, each text past
    `limit` refused first."""
    from server.embedding._provider import check_size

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


def _timeout(choice: Choice) -> float:
    """How long one of the call's requests may take: a job's or a verification's
    `embedding_route_job_timeout_s`; a search's query half of `memory_search_embed_bound_s`
    (read now), so the deployment's embedder still answers inside the bound; a request's
    `embedding_route_request_timeout_s`."""
    if embedding_route.is_verifying() or (customer.job_call() and not choice.searching):
        return settings.embedding_route_job_timeout_s
    timeout = settings.embedding_route_request_timeout_s
    bound = float(settings.memory_search_embed_bound_s)
    if choice.searching and bound > 0:
        return min(timeout, bound / 2)
    return timeout


async def _post(embedder: Routable, choice: Choice, texts: list[str]) -> list[list[float]]:
    route = choice.route
    vectors, tokens = await transport.post(
        transport.Call(
            org=route.org,
            base_url=route.base_url,
            key=route.key,
            concurrency=route.concurrency,
            admitted=Admission(
                route.admitted_host,
                route.admitted_private,
                route.admitted_ranges,
                loopback=settings.embedding_route_allow_loopback_http,
            ),
            model=embedder.route_model(),
            dimensions=embedder.route_dimensions(),
            dim=embedder.dim,
            timeout_s=_timeout(choice),
            role=route.role,
            pooled=not embedding_route.is_verifying(),
        ),
        texts,
    )
    from server.observability.cost_accumulator import report_embed

    # The org's own compute: its tokens are counted, at no cost to the deployment, and
    # estimated where the route states none.
    counted = tokens or sum(map(estimated_tokens, texts))
    report_embed(embedder.model_name, counted, estimated=not tokens, org_compute=True)
    return vectors


def unit(vectors: list[list[float]]) -> list[list[float]]:
    """Each vector scaled to unit length, as the local embedder's own are."""
    out = []
    for vec in vectors:
        norm = math.sqrt(sum(x * x for x in vec))
        out.append([x / norm for x in vec] if norm else vec)
    return out

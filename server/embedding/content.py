"""The content namespaces' embedder under the Postgres authority
(docs/architecture/content-shards.md#vectors-of-record): the served embedder's vectors cut
to the prefix a content model names, 1,024 dims by default, while memories keep the served
width. With `content_embedding_provider` `compatible`, the endpoint's model embeds at its
native 1,024 dims through the client of any compatible endpoint, with the same per-org
cache (docs/architecture/content-shards.md#the-content-embedder).

The model is the namespace's, never the configured one: a query embeds with its serving
model (`model_switch.serving_model`), a chunk with each model it is queued under, so a
namespace switching models keeps its searches during the switch. This process embeds a
prefix of the served model and the endpoint's model (`settings.content_model_refusal`), and
a query also with the previous endpoint model, at its own endpoint
(`settings.content_previous_model`); any other model is unavailable to it, as an endpoint
that is down is, until the namespace's switch to the configured model flips. A search over
memories and documents embeds its query for both (`query_vectors`): with a prefix, one
embed whose full vector reads memories and whose prefix reads documents; with an endpoint,
one embed for each, sent at once. A search of content shards alone embeds its query for
documents only (`documents_vector`). Each takes the namespaces the search reads, which
decide whether an org's embedding route carries the query (`embedding_route.reading`); the
endpoint's embedders are stood in for by the org's `content` route, each in the space of
its model at its endpoint (`content_space`).
"""

from __future__ import annotations

import asyncio

import httpx

from server.core.embedding_space import fingerprint, public_identity
from server.core.errors import ModelCallRefused, ProviderUnavailableError
from server.core.provider_keys import content_embedding_key
from server.core.vectors.prefix import CONTENT_DIMS
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.embedder import get_embedder
from server.embedding.prefix import PrefixEmbedder
from server.llm import embedding_route
from server.llm.embedding_route import Reads, Role
from server.settings import settings


def content_space(model: str, base_url: str) -> str:
    """The embedding space of the content endpoint's `model` at `base_url`, as an org's
    `content` route is verified for it: the fingerprint of its public identity."""
    values = {
        "embedding_provider": "compatible",
        "embedding_model": model,
        "embedding_dim": CONTENT_DIMS,
        "embedding_base_url": base_url,
        "embedding_send_dimensions": False,
    }
    return fingerprint(*public_identity(values))


def route_role(model: str) -> Role:
    """The role of an org's route that `content_embedder`'s calls under `model` go through:
    `content` for the endpoint's model under `content_embedding_provider` compatible, else
    the served embedder's. Under compatible, ValueError for content settings
    `settings.content_model` refuses."""
    if settings.content_embedding_provider == "compatible" and model == settings.content_model():
        return "content"
    return embedding_route.ROLE


def content_embedder(model: str) -> PrefixEmbedder | CompatibleEmbedder:
    """The embedder of a content namespace's chunks or queries under `model`: the endpoint
    when `model` is its model under `content_embedding_provider` compatible
    (`route_role`), which must answer as that model, else the served embedder cut to
    `model`, a prefix label of the served model. ProviderUnavailableError for a model this
    process cannot embed with; under compatible, ValueError for content settings
    `settings.content_model` refuses."""
    if route_role(model) == "content":
        return CompatibleEmbedder(
            model=model,
            dim=CONTENT_DIMS,
            base_url=settings.content_embedding_base_url,
            api_key=content_embedding_key(),
            max_input_tokens=settings.content_embedding_max_input_tokens or None,
            check_model=True,
            space=content_space(model, settings.content_embedding_base_url),
            route_role="content",
        )
    if why := settings.content_model_refusal(model):
        raise ProviderUnavailableError(
            f"this process cannot embed with the content model {model}: {why}", model=model
        )
    return PrefixEmbedder(base=get_embedder(), spec=model)


def query_embedder(model: str) -> PrefixEmbedder | CompatibleEmbedder:
    """The embedder of a query of a namespace serving `model`: for the previous model, its
    endpoint, which embeds queries alone and cuts a long one itself; else
    `content_embedder`'s. ValueError for previous settings `settings.content_previous_model`
    refuses."""
    if model == settings.content_previous_model():
        return CompatibleEmbedder(
            model=model,
            dim=CONTENT_DIMS,
            base_url=settings.content_embedding_previous_base_url,
            api_key=content_embedding_key(),
            check_model=True,
            space=content_space(model, settings.content_embedding_previous_base_url),
            route_role="content",
        )
    return content_embedder(model)


async def _documents_vector(
    embedder: PrefixEmbedder | CompatibleEmbedder, text: str
) -> list[float] | None:
    """The vector of `text` for documents, or None when the call fails the way a call the
    answer can do without falls back (server/llm/endpoint_posture.py): its provider did not
    answer, the endpoint was refused before a byte left (a restricted scope's insecure
    endpoint), or it answered a 4xx that is not retried (a query past a non-truncating
    endpoint's input limit, a refused key). The documents' vector leg is then lost, and
    the lexical leg still answers."""
    try:
        return await embedder.embed(text)
    except (ProviderUnavailableError, ModelCallRefused):
        return None
    except httpx.HTTPStatusError as e:
        if 400 <= e.response.status_code < 500:
            return None
        raise


async def documents_vector(text: str, model: str, *, reads: Reads) -> list[float] | None:
    """A query's vector for documents whose namespace serves `model`, alone: a content
    search embeds no memories vector. `reads`: the namespaces the search reads with it.
    None when this process cannot embed with `model` or the call fails as
    `_documents_vector` falls back."""
    try:
        embedder = query_embedder(model)
    except ProviderUnavailableError:
        return None
    with embedding_route.reading(reads):
        return await _documents_vector(embedder, text)


async def query_vectors(
    text: str, model: str, *, reads: Reads
) -> tuple[list[float], list[float] | None]:
    """`_query_vectors` for a search reading `reads` with them."""
    with embedding_route.reading(reads):
        return await _query_vectors(text, model)


async def _query_vectors(text: str, model: str) -> tuple[list[float], list[float] | None]:
    """A query's vector for memories and its vector for documents whose namespace serves
    `model`. With a prefix, one embed by the served embedder and its prefix at `model`'s
    width, renormalised. With an endpoint, the served embedder's and the endpoint's embeds
    at once: each provider client counts its wait as provider time
    (`request_work.provider_wait`), overlapping waits once. The documents vector is None
    while the endpoint is unavailable, or `model` is one this process cannot embed with, so
    only the documents' vector leg is lost; a failed memories embed raises and stops the
    endpoint's call."""
    try:
        embedder = query_embedder(model)
    except ProviderUnavailableError:
        return await get_embedder().embed(text), None
    if isinstance(embedder, PrefixEmbedder):
        full = await embedder.base.embed(text)
        return full, embedder.project(full)
    documents = asyncio.create_task(_documents_vector(embedder, text))
    try:
        memories = await get_embedder().embed(text)
    except BaseException:
        documents.cancel()
        # Wait for it to stop, so it sends no retry after this call has failed.
        await asyncio.gather(documents, return_exceptions=True)
        raise
    return memories, await documents
